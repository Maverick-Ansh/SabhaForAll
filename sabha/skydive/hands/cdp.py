"""Async Chrome DevTools Protocol (CDP) client over aiohttp WebSockets.

Uses a single browser-level WebSocket connection with flattened target sessions
(`Target.attachToTarget(..., flatten=True)`) so every tab shares one socket and routes
commands/events by `sessionId`. Pending command futures are cleanly failed if the socket
drops, and every command has an explicit timeout so a wedged renderer never hangs the daemon.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 15.0
MAX_WS_MSG_SIZE = 64 * 1024 * 1024  # 64 MiB: screenshots/DOM snapshots can exceed aiohttp's 4 MiB default


class CDPError(Exception):
    """Base error for CDP client failures."""


class CDPCommandError(CDPError):
    """Chrome returned a protocol error for a CDP command."""

    def __init__(self, method: str, code: int, message: str, data: Any = None) -> None:
        self.method = method
        self.code = code
        self.message = message
        self.data = data
        detail = f"{method} failed ({code}): {message}"
        if data:
            detail = f"{detail} [{data}]"
        super().__init__(detail)


class CDPTimeoutError(CDPError, TimeoutError):
    """A CDP command or event wait did not finish within its timeout."""


class CDPDisconnected(CDPError, ConnectionError):
    """The browser CDP WebSocket closed or dropped."""


EventCallback = Callable[[dict[str, Any]], Any]


class CDPSession:
    """Bound view of a flattened CDP session (`sessionId`) on a shared `CDPClient`."""

    def __init__(self, client: CDPClient, session_id: str) -> None:
        self.client = client
        self.session_id = session_id

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> dict[str, Any]:
        return await self.client.send(method, params, session_id=self.session_id, timeout=timeout)

    def on(self, method: str, callback: EventCallback) -> Callable[[], None]:
        return self.client.on(method, callback, session_id=self.session_id)

    def events(
        self,
        method: str | None = None,
        *,
        maxsize: int = 0,
    ) -> AsyncIterator[asyncio.Queue[tuple[str, dict[str, Any]]]]:
        return self.client.events(method, session_id=self.session_id, maxsize=maxsize)

    async def wait_for_event(
        self,
        method: str,
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> dict[str, Any]:
        return await self.client.wait_for_event(
            method,
            session_id=self.session_id,
            predicate=predicate,
            timeout=timeout,
        )


class CDPClient:
    """Async browser-level CDP client over aiohttp WebSockets."""

    def __init__(
        self,
        ws_url: str,
        *,
        http_session: aiohttp.ClientSession | None = None,
        default_timeout: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.ws_url = ws_url
        self._external_http = http_session is not None
        self._http: aiohttp.ClientSession | None = http_session
        self._default_timeout = default_timeout
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        # Event subscribers keyed by (session_id, method), where method=None subscribes to all events on that session.
        self._callbacks: dict[tuple[str | None, str | None], list[EventCallback]] = {}
        self._queues: dict[tuple[str | None, str | None], list[asyncio.Queue[tuple[str, dict[str, Any]]]]] = {}
        self._disconnect_callbacks: list[Callable[[Exception], Any]] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._close_reason: Exception | None = None

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed and not self._closed

    async def connect(self, *, timeout: float = DEFAULT_TIMEOUT_S) -> None:
        """Open the browser-level WebSocket without sending an Origin header."""
        if self._ws is not None and not self._ws.closed:
            return
        self._closed = False
        self._close_reason = None
        if self._http is None:
            self._http = aiohttp.ClientSession()
        # Chrome rejects CDP WebSocket connections carrying a foreign Origin header; keep Origin absent.
        self._ws = await asyncio.wait_for(
            self._http.ws_connect(
                self.ws_url,
                origin=None,
                max_msg_size=MAX_WS_MSG_SIZE,
                autoping=True,
                heartbeat=20.0,
            ),
            timeout=timeout,
        )
        self._reader_task = asyncio.create_task(self._reader_loop(), name="cdp-reader")

    async def close(self) -> None:
        """Close the WebSocket and fail any remaining pending commands."""
        if self._closed and self._ws is None and self._http is None:
            return
        self._closed = True
        ws = self._ws
        self._ws = None
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        reader = self._reader_task
        self._reader_task = None
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except (asyncio.CancelledError, Exception):
                pass
        self._fail_all(CDPDisconnected("CDP client closed"))
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        if self._http is not None and not self._external_http:
            try:
                await self._http.close()
            except Exception:
                pass
            self._http = None

    def session(self, session_id: str) -> CDPSession:
        """Return a session-bound view for a flattened target session."""
        return CDPSession(self, session_id)

    async def attach(self, target_id: str, *, timeout: float | None = None) -> CDPSession:
        """Attach to a target with `flatten=True` and return its `CDPSession`."""
        res = await self.send(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            timeout=timeout,
        )
        return CDPSession(self, str(res["sessionId"]))

    async def detach(self, session_id: str, *, timeout: float = 5.0) -> None:
        """Detach a flattened session and remove any subscribers bound to it."""
        self.clear_session_listeners(session_id)
        if not self.connected:
            return
        try:
            await self.send("Target.detachFromTarget", {"sessionId": session_id}, timeout=timeout)
        except CDPError:
            pass

    def clear_session_listeners(self, session_id: str) -> None:
        """Remove all callbacks and queues registered for a detached session."""
        for key in [k for k in self._callbacks if k[0] == session_id]:
            del self._callbacks[key]
        for key in [k for k in self._queues if k[0] == session_id]:
            del self._queues[key]

    def on(
        self,
        method: str | None,
        callback: EventCallback,
        *,
        session_id: str | None = None,
    ) -> Callable[[], None]:
        """Subscribe a sync or async callback to CDP events for `(session_id, method)`.

        Pass `session_id=None` for browser-level events and `method=None` to receive all
        events on that session. Returns an unsubscribe callable.
        """
        key = (session_id, method)
        bucket = self._callbacks.setdefault(key, [])
        bucket.append(callback)

        def unsubscribe() -> None:
            lst = self._callbacks.get(key)
            if lst is None:
                return
            try:
                lst.remove(callback)
            except ValueError:
                pass
            if not lst:
                self._callbacks.pop(key, None)

        return unsubscribe

    def on_disconnect(self, callback: Callable[[Exception], Any]) -> Callable[[], None]:
        """Register a callback invoked once if the underlying WebSocket drops."""
        self._disconnect_callbacks.append(callback)

        def unsubscribe() -> None:
            try:
                self._disconnect_callbacks.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    @asynccontextmanager
    async def events(
        self,
        method: str | None = None,
        *,
        session_id: str | None = None,
        maxsize: int = 0,
    ) -> AsyncIterator[asyncio.Queue[tuple[str, dict[str, Any]]]]:
        """Context manager yielding an asyncio.Queue of `(method, params)` events."""
        key = (session_id, method)
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=maxsize)
        self._queues.setdefault(key, []).append(queue)
        try:
            yield queue
        finally:
            lst = self._queues.get(key)
            if lst is not None:
                try:
                    lst.remove(queue)
                except ValueError:
                    pass
                if not lst:
                    self._queues.pop(key, None)

    async def wait_for_event(
        self,
        method: str,
        *,
        session_id: str | None = None,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Wait for the next matching CDP event or raise `CDPTimeoutError` / `CDPDisconnected`."""
        if not self.connected:
            raise self._close_reason or CDPDisconnected("CDP socket is not connected")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()

        def _on_event(params: dict[str, Any]) -> None:
            if fut.done():
                return
            try:
                if predicate is None or predicate(params):
                    fut.set_result(params)
            except Exception as exc:
                fut.set_exception(exc)

        def _on_disc(exc: Exception) -> None:
            if not fut.done():
                fut.set_exception(exc)

        unsub_ev = self.on(method, _on_event, session_id=session_id)
        unsub_dc = self.on_disconnect(_on_disc)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            raise CDPTimeoutError(f"timed out after {timeout:.1f}s waiting for {method}") from None
        finally:
            unsub_ev()
            unsub_dc()

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a CDP command and await its result dict with a strict timeout."""
        if not self.connected or self._ws is None:
            raise self._close_reason or CDPDisconnected("CDP socket is not connected")

        self._next_id += 1
        cmd_id = self._next_id
        payload: dict[str, Any] = {"id": cmd_id, "method": method}
        if params:
            payload["params"] = params
        if session_id is not None:
            payload["sessionId"] = session_id

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = (method, fut)

        try:
            await self._ws.send_str(json.dumps(payload, separators=(",", ":")))
        except Exception as exc:
            self._pending.pop(cmd_id, None)
            err = CDPDisconnected(f"failed to send {method}: {exc}")
            self._fail_all(err)
            raise err from exc

        eff_timeout = self._default_timeout if timeout is None else timeout
        try:
            return await asyncio.wait_for(fut, timeout=eff_timeout)
        except TimeoutError:
            self._pending.pop(cmd_id, None)
            raise CDPTimeoutError(f"CDP command {method} timed out after {eff_timeout:.1f}s") from None
        except asyncio.CancelledError:
            self._pending.pop(cmd_id, None)
            raise

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None and not isinstance(exc, (CDPError, asyncio.CancelledError)):
                    log.debug("CDP background task error: %r", exc)

        task.add_done_callback(_done)

    def _dispatch_event(self, session_id: str | None, method: str, params: dict[str, Any]) -> None:
        for key in ((session_id, method), (session_id, None)):
            for cb in list(self._callbacks.get(key, ())):
                try:
                    res = cb(params)
                    if asyncio.iscoroutine(res):
                        self._track_task(asyncio.create_task(res))
                except Exception:
                    log.exception("CDP event callback failed for %s", method)
            for queue in list(self._queues.get(key, ())):
                try:
                    queue.put_nowait((method, params))
                except asyncio.QueueFull:
                    log.warning("CDP event queue full for %s; dropping event", method)

    def _fail_all(self, exc: Exception) -> None:
        if self._close_reason is None:
            self._close_reason = exc
        pending = list(self._pending.values())
        self._pending.clear()
        for _method, fut in pending:
            if not fut.done():
                fut.set_exception(exc)
        callbacks = list(self._disconnect_callbacks)
        self._disconnect_callbacks.clear()
        for cb in callbacks:
            try:
                res = cb(exc)
                if asyncio.iscoroutine(res):
                    self._track_task(asyncio.create_task(res))
            except Exception:
                log.exception("CDP disconnect callback failed")

    async def _reader_loop(self) -> None:
        ws = self._ws
        reason: Exception = CDPDisconnected("CDP WebSocket closed")
        try:
            assert ws is not None
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        log.warning("Ignoring non-JSON CDP frame")
                        continue
                    if "id" in data:
                        cmd_id = data["id"]
                        entry = self._pending.pop(cmd_id, None)
                        if entry is None:
                            continue
                        method, fut = entry
                        if fut.done():
                            continue
                        if "error" in data:
                            err = data["error"]
                            fut.set_exception(
                                CDPCommandError(
                                    method=method,
                                    code=int(err.get("code", -1)),
                                    message=str(err.get("message", "unknown CDP error")),
                                    data=err.get("data"),
                                )
                            )
                        else:
                            fut.set_result(data.get("result") or {})
                    elif "method" in data:
                        self._dispatch_event(
                            data.get("sessionId"),
                            str(data["method"]),
                            data.get("params") or {},
                        )
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                    reason = CDPDisconnected(f"CDP WebSocket closed (code={ws.close_code})")
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    reason = CDPDisconnected(f"CDP WebSocket error: {ws.exception()}")
                    break
        except asyncio.CancelledError:
            reason = CDPDisconnected("CDP reader cancelled")
            raise
        except Exception as exc:
            reason = CDPDisconnected(f"CDP reader failed: {exc}")
        finally:
            self._closed = True
            self._fail_all(reason)
