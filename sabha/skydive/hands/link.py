"""Outbound authenticated link socket & rendezvous watcher for Sabha Skydive hands.

Implements docs/SKYDIVE.md sections 3.2 & 3.3:
- Streams encrypted ntfy announcements via `rendezvous.Watcher`.
- Dials `wss://<origin>/api/skydive/link` (TLS verified, no Origin header, 8 MiB frame limit).
- Runs the mutual HMAC handshake (`hands_hello` -> `challenge` -> `hands_answer` -> sealed `ready`).
- Single reader task + single serialized seal-and-send writer task per connection.
- Sends `{"t": "ping"}` every 15 s, responds to peer pings with `{"t": "pong"}`, declares dead
  after 45 s without an authenticated frame, and reconnects with 1..30 s + 30% jitter backoff.
- After 3 consecutive failed auth proofs on a URL, pauses that URL for 5 minutes (300 s).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import socket
import time
from collections.abc import Callable
from typing import Any

import aiohttp

from sabha.skydive import protocol, rendezvous

log = logging.getLogger("sabha.skydive.hands.link")

HANDSHAKE_TIMEOUT_S = 10.0
AUTH_FAIL_LIMIT = 3
AUTH_FAIL_PAUSE_S = 300.0
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 30.0
OUTBOX_MAXSIZE = 256


def _ws_url_for_origin(origin: str) -> str:
    if origin.startswith("https://"):
        return "wss://" + origin[len("https://") :] + "/api/skydive/link"
    if origin.startswith("http://"):
        return "ws://" + origin[len("http://") :] + "/api/skydive/link"
    raise ValueError(f"unsupported hub origin: {origin!r}")


class LinkClient:
    """Persistent outbound link from the laptop hands to the Kaggle Sabha hub."""

    def __init__(
        self,
        key: bytes,
        *,
        on_frame: Callable[[dict[str, Any]], Any],
        on_connected: Callable[[str, str, str], Any] | None = None,
        on_disconnected: Callable[[str], Any] | None = None,
        on_state_change: Callable[[], Any] | None = None,
        device: str | None = None,
        caps_provider: Callable[[], dict[str, Any]] | None = None,
        ntfy_server: str | None = None,
        hub_url_override: str = "",
        cached_url: str = "",
        cached_boot: str = "",
        cached_ts: float = 0.0,
        allow_http_loopback: bool = False,
        use_watcher: bool = True,
        ping_s: float = protocol.PING_S,
        dead_s: float = protocol.DEAD_S,
        handshake_timeout_s: float = HANDSHAKE_TIMEOUT_S,
        auth_fail_limit: int = AUTH_FAIL_LIMIT,
        auth_fail_pause_s: float = AUTH_FAIL_PAUSE_S,
        backoff_base_s: float = BACKOFF_BASE_S,
        backoff_max_s: float = BACKOFF_MAX_S,
        ssl_context: Any = None,
    ) -> None:
        self.key = key
        self._on_frame = on_frame
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._on_state_change = on_state_change
        self.device = (device or socket.gethostname() or "laptop")[:80]
        self._caps_provider = caps_provider
        self.allow_http_loopback = allow_http_loopback
        self.use_watcher = use_watcher
        self.ping_s = float(ping_s)
        self.dead_s = float(dead_s)
        self.handshake_timeout_s = float(handshake_timeout_s)
        self.auth_fail_limit = int(auth_fail_limit)
        self.auth_fail_pause_s = float(auth_fail_pause_s)
        self.backoff_base_s = float(backoff_base_s)
        self.backoff_max_s = float(backoff_max_s)
        self._ssl_context = ssl_context

        self.hub_url_override = self._normalize_origin(hub_url_override) or ""
        self.cached_url = self._normalize_origin(cached_url) or ""
        self.cached_boot = cached_boot
        self.cached_ts = float(cached_ts)

        self.watcher = rendezvous.Watcher(
            key,
            self._handle_announce,
            server=ntfy_server,
            allow_http_loopback=allow_http_loopback,
        )
        self.latest_announce: dict[str, Any] | None = None

        # Connection state exposed to daemon/console.
        self.link_state: str = "disconnected"  # disconnected | connecting | connected | auth_failed
        self.last_error: str = ""
        self.connected_url: str = ""
        self.session_id: str = ""
        self.boot_id: str = ""

        # Auth failure tracking per origin URL.
        self._auth_failures: dict[str, int] = {}
        self._paused_until: dict[str, float] = {}

        # Runtime tasks and synchronization.
        self._running = False
        self._main_task: asyncio.Task[None] | None = None
        self._watcher_task: asyncio.Task[None] | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._channel: protocol.Channel | None = None
        self._outbox: asyncio.Queue[dict[str, Any] | None] | None = None
        self._last_rx: float = 0.0
        self._wake_event = asyncio.Event()
        self._boot_event = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self.link_state == "connected" and self._ws is not None and not self._ws.closed

    @property
    def watcher_state(self) -> str:
        return self.watcher.state if self.use_watcher else "disabled"

    def connection_snapshot(self) -> dict[str, Any]:
        return {
            "watcher": self.watcher_state,
            "watcher_error": self.watcher.last_error if self.use_watcher else "",
            "link": self.link_state,
            "link_error": self.last_error,
            "box": {
                "url": self.connected_url or self.cached_url or (self.latest_announce or {}).get("url", ""),
                "boot": self.boot_id or self.cached_boot or (self.latest_announce or {}).get("box", ""),
                "session": self.session_id,
            },
        }

    def _normalize_origin(self, url: str) -> str | None:
        if not url:
            return None
        return rendezvous.bare_origin(url, allow_http_loopback=self.allow_http_loopback)

    def _notify_state(self) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change()
            except Exception:
                log.exception("state change callback failed")

    def set_hub_url_override(self, url: str) -> bool:
        cleaned = (url or "").strip()
        if not cleaned:
            self.hub_url_override = ""
            self._wake_event.set()
            self._notify_state()
            return True
        origin = self._normalize_origin(cleaned)
        if origin is None:
            return False
        self.hub_url_override = origin
        # Clearing pause on manual user override lets an explicit retry run immediately.
        self._paused_until.pop(origin, None)
        self._auth_failures.pop(origin, None)
        self._wake_event.set()
        self._notify_state()
        return True

    def is_url_paused(self, origin: str, *, now: float | None = None) -> bool:
        until = self._paused_until.get(origin)
        if until is None:
            return False
        t = time.monotonic() if now is None else now
        if t >= until:
            self._paused_until.pop(origin, None)
            self._auth_failures.pop(origin, None)
            return False
        return True

    def _record_auth_failure(self, origin: str) -> bool:
        """Increment consecutive auth proof failures for `origin`. Returns True when paused."""
        cnt = self._auth_failures.get(origin, 0) + 1
        self._auth_failures[origin] = cnt
        if cnt >= self.auth_fail_limit:
            self._paused_until[origin] = time.monotonic() + self.auth_fail_pause_s
            log.warning(
                "skydive link: %d failed auth proofs on %s; pausing this URL for %.0fs",
                cnt,
                origin,
                self.auth_fail_pause_s,
            )
            return True
        return False

    def _handle_announce(self, doc: dict[str, Any]) -> None:
        self.latest_announce = dict(doc)
        self._boot_event.set()
        # A new announcement never replaces a healthy connection; it only wakes reconnect when down.
        if not self.connected:
            self._wake_event.set()
        self._notify_state()

    def inject_announcement(self, doc: dict[str, Any]) -> None:
        """Feed a validated announcement directly (useful in tests and local helpers)."""
        self._handle_announce(doc)

    async def wait_for_new_boot(
        self,
        old_boot: str,
        *,
        timeout: float = 1500.0,
        stop_event: asyncio.Event | None = None,
    ) -> dict[str, Any] | None:
        """Wait until rendezvous delivers a fresh announcement whose `box` boot id differs from `old_boot`."""
        deadline = time.monotonic() + timeout
        while True:
            ann = self.latest_announce
            if ann and rendezvous.fresh(ann):
                boot = str(ann.get("box") or "")
                if boot and boot != old_boot:
                    return dict(ann)
            if stop_event is not None and stop_event.is_set():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self._boot_event.clear()
            waiters = [asyncio.create_task(self._boot_event.wait())]
            if stop_event is not None:
                waiters.append(asyncio.create_task(stop_event.wait()))
            try:
                done, pending = await asyncio.wait(
                    waiters,
                    timeout=min(remaining, 1.0),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for w in waiters:
                    w.cancel()
                raise

    def _pick_origin(self) -> str | None:
        candidates: list[str] = []
        if self.hub_url_override:
            candidates.append(self.hub_url_override)
        if self.latest_announce and rendezvous.fresh(self.latest_announce):
            ann_url = self._normalize_origin(str(self.latest_announce.get("url") or ""))
            if ann_url and ann_url not in candidates:
                candidates.append(ann_url)
        if self.cached_url and self.cached_url not in candidates:
            candidates.append(self.cached_url)

        for origin in candidates:
            if not self.is_url_paused(origin):
                return origin
        return None

    # ------------------------------------------------------------------ lifecycle & sending

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        loop = asyncio.get_running_loop()
        if self.use_watcher:
            self._watcher_task = loop.create_task(self._run_watcher(), name="skydive-watcher")
        self._main_task = loop.create_task(self._run_loop(), name="skydive-link")

    async def stop(self) -> None:
        self._running = False
        self._wake_event.set()
        ws = self._ws
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
        for task in (self._main_task, self._watcher_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._main_task = None
        self._watcher_task = None
        self._ws = None
        self._channel = None
        self._outbox = None
        self.link_state = "disconnected"
        self._notify_state()

    def send(self, frame: dict[str, Any]) -> bool:
        """Enqueue one frame for the serialized seal-and-send writer. Non-blocking; safe from reader."""
        outbox = self._outbox
        if not self.connected or outbox is None:
            return False
        try:
            outbox.put_nowait(frame)
            return True
        except asyncio.QueueFull:
            log.warning("skydive link outbox full; dropping frame t=%r", frame.get("t"))
            return False

    async def _run_watcher(self) -> None:
        try:
            await self.watcher.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("skydive rendezvous watcher crashed")

    async def _run_loop(self) -> None:
        backoff = self.backoff_base_s
        while self._running:
            origin = self._pick_origin()
            if origin is None:
                if self.link_state != "auth_failed":
                    self.link_state = "disconnected"
                self._notify_state()
                self._wake_event.clear()
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=min(backoff, 2.0))
                except TimeoutError:
                    pass
                continue

            established, reason = await self._run_session(origin)
            if not self._running:
                break
            if established:
                backoff = self.backoff_base_s

            # Wait backoff + up to 30% jitter, waking immediately if a new URL arrives.
            delay = backoff * (1.0 + random.random() * 0.3)
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
                # Woke up due to new announcement or override: reset backoff to dial promptly.
                backoff = self.backoff_base_s
            except TimeoutError:
                backoff = min(self.backoff_max_s, backoff * 2.0)

    async def _run_session(self, origin: str) -> tuple[bool, str]:
        """Connect, authenticate, and pump frames until closed or error. Returns `(established, reason)`."""
        ws_url = _ws_url_for_origin(origin)
        self.link_state = "connecting"
        self.last_error = ""
        self._notify_state()

        established = False
        disconnect_reason = "closed"
        ssl_param: Any = True if ws_url.startswith("wss://") else False
        if self._ssl_context is not None and ws_url.startswith("wss://"):
            ssl_param = self._ssl_context

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=self.handshake_timeout_s)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http:
                ws = await asyncio.wait_for(
                    http.ws_connect(
                        ws_url,
                        origin=None,
                        max_msg_size=protocol.MAX_FRAME,
                        autoping=False,
                        ssl=ssl_param,
                    ),
                    timeout=self.handshake_timeout_s,
                )
                try:
                    channel, ready = await self._handshake(ws, origin)
                except protocol.AuthError as exc:
                    self._record_auth_failure(origin)
                    self.link_state = "auth_failed"
                    self.last_error = str(exc)
                    self._notify_state()
                    await ws.close()
                    return False, str(exc)
                except (protocol.ProtocolError, TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
                    self.link_state = "disconnected"
                    self.last_error = str(exc)
                    self._notify_state()
                    await ws.close()
                    return False, str(exc)

                # Handshake succeeded!
                established = True
                self._auth_failures.pop(origin, None)
                self._paused_until.pop(origin, None)

                self._ws = ws
                self._channel = channel
                self._outbox = asyncio.Queue(maxsize=OUTBOX_MAXSIZE)
                self._last_rx = time.monotonic()
                self.connected_url = origin
                self.cached_url = origin
                self.session_id = str(ready.get("session") or "")
                self.boot_id = str(ready.get("boot") or "")
                self.cached_boot = self.boot_id
                self.cached_ts = time.time()
                self.link_state = "connected"
                self.last_error = ""
                self._notify_state()

                writer = asyncio.create_task(self._writer_loop(ws, channel, self._outbox), name="skydive-writer")
                liveness = asyncio.create_task(self._liveness_loop(ws), name="skydive-liveness")
                reader = asyncio.create_task(self._reader_loop(ws, channel), name="skydive-reader")

                if self._on_connected is not None:
                    try:
                        res = self._on_connected(self.session_id, self.boot_id, origin)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:
                        log.exception("on_connected callback failed")

                try:
                    done, pending = await asyncio.wait(
                        {reader, writer, liveness},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in done:
                        if not task.cancelled():
                            exc = task.exception()
                            if exc is not None:
                                disconnect_reason = str(exc) or type(exc).__name__
                            elif task is reader:
                                disconnect_reason = task.result() or "closed"
                    for p in pending:
                        p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                finally:
                    if not ws.closed:
                        try:
                            await ws.close()
                        except Exception:
                            pass
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            disconnect_reason = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            disconnect_reason = f"{type(exc).__name__}: {exc}"
            log.exception("unexpected error in link session")
        finally:
            was_connected = self.link_state == "connected"
            self._ws = None
            self._channel = None
            self._outbox = None
            if self.link_state != "auth_failed":
                self.link_state = "disconnected"
            self.last_error = disconnect_reason
            self._notify_state()
            if was_connected and self._on_disconnected is not None:
                try:
                    res = self._on_disconnected(disconnect_reason)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    log.exception("on_disconnected callback failed")

        return established, disconnect_reason

    async def _handshake(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        origin: str,
    ) -> tuple[protocol.Channel, dict[str, Any]]:
        caps = self._caps_provider() if self._caps_provider is not None else {"desktop": False}
        hello, nh = protocol.hands_hello(self.device, caps)
        await ws.send_str(json.dumps(hello, separators=(",", ":")))

        msg = await asyncio.wait_for(ws.receive(), timeout=self.handshake_timeout_s)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise protocol.ProtocolError(f"expected text challenge frame, got {msg.type.name}")
        try:
            challenge = json.loads(msg.data)
        except ValueError as exc:
            raise protocol.ProtocolError(f"challenge is not JSON: {exc}") from None

        auth, channel = protocol.hands_answer(self.key, nh, challenge)
        await ws.send_str(json.dumps(auth, separators=(",", ":")))

        msg2 = await asyncio.wait_for(ws.receive(), timeout=self.handshake_timeout_s)
        if msg2.type != aiohttp.WSMsgType.TEXT:
            # Hub closed after rejecting our auth proof -> treat as AuthError so repeated bad key pauses URL.
            raise protocol.AuthError(f"hub closed before ready ({msg2.type.name})")

        ready = channel.open(msg2.data)
        if ready.get("t") != "ready":
            raise protocol.ProtocolError(f"expected ready frame, got {ready.get('t')!r}")
        if not isinstance(ready.get("session"), str) or not ready.get("session"):
            raise protocol.ProtocolError("ready frame missing session")
        return channel, ready

    async def _reader_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        channel: protocol.Channel,
    ) -> str:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    frame = channel.open(msg.data)
                except protocol.ProtocolError as exc:
                    log.warning("skydive link protocol error: %s", exc)
                    await ws.close()
                    return str(exc)
                self._last_rx = time.monotonic()
                ftype = frame.get("t")
                if ftype == "ping":
                    pong: dict[str, Any] = {"t": "pong"}
                    if "id" in frame:
                        pong["re"] = frame["id"]
                    self.send(pong)
                    continue
                if ftype == "pong":
                    continue
                try:
                    res = self._on_frame(frame)
                    if asyncio.iscoroutine(res):
                        # Never block the reader loop; schedule coroutine as background task.
                        asyncio.create_task(res)
                except Exception:
                    log.exception("frame handler failed for t=%r", ftype)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                log.warning("skydive link received binary frame; closing")
                await ws.close()
                return "binary frame rejected"
            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                return f"socket closed ({ws.close_code})"
            elif msg.type == aiohttp.WSMsgType.ERROR:
                return f"socket error: {ws.exception()}"
        return "socket closed"

    async def _writer_loop(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        channel: protocol.Channel,
        outbox: asyncio.Queue[dict[str, Any] | None],
    ) -> None:
        while True:
            frame = await outbox.get()
            if frame is None:
                return
            sealed = channel.seal(frame)
            await ws.send_str(sealed)

    async def _liveness_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        next_ping = time.monotonic() + self.ping_s
        step = max(0.05, min(self.ping_s / 2.0, self.dead_s / 4.0, 1.0))
        while True:
            await asyncio.sleep(step)
            now = time.monotonic()
            if now - self._last_rx > self.dead_s:
                log.warning("skydive link timed out (no authenticated frame for %.1fs)", now - self._last_rx)
                await ws.close()
                return
            if now >= next_ping:
                self.send({"t": "ping"})
                next_ping = now + self.ping_s
