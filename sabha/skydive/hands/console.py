"""Local-only HTTP console server for Sabha Skydive hands (docs/SKYDIVE.md section 6).

Security invariants:
- Binds strictly to `127.0.0.1:<port>`.
- Rejects any request whose `Host` header is not exactly `127.0.0.1:<port>` or `localhost:<port>`.
- Rejects any request carrying a foreign `Origin` header (must equal the console's own origin).
- Sends no CORS headers; sets `Cache-Control: no-store`, `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and
  `Content-Security-Policy: default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'`.
- Requires the random console token in header `X-Skydive-Console` (constant-time compare)
  on EVERY `/api/*` endpoint, including `/api/events`, `/api/live.jpg`, `/api/launcher/shot.jpg`.
- Static HTML/JS/CSS carry zero inline script or inline style, and render text strictly via `textContent`.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from sabha.skydive.hands.daemon import HandsDaemon

log = logging.getLogger("sabha.skydive.hands.console")

_ASSETS_DIR = Path(__file__).resolve().parent
TOKEN_HEADER = "X-Skydive-Console"
CSP_HEADER = "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'"


def _apply_security_headers(resp: web.StreamResponse) -> web.StreamResponse:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = CSP_HEADER
    return resp


class ConsoleServer:
    """Local aiohttp console bound strictly to 127.0.0.1."""

    def __init__(
        self,
        daemon: HandsDaemon,
        *,
        host: str = "127.0.0.1",
        port: int | None = None,
        token: str | None = None,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("ConsoleServer must bind strictly to 127.0.0.1")
        self.daemon = daemon
        self.host = "127.0.0.1"
        self.requested_port = daemon.config.console_port if port is None else int(port)
        self.port: int = self.requested_port
        self.token: str = (token if token is not None else daemon.config.console_token).strip()
        if not self.token:
            raise ValueError("ConsoleServer requires a non-empty random console token")

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._sse_responses: set[web.StreamResponse] = set()
        self._sse_queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._stopping = False
        self.app = self._build_app()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#t={self.token}"

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _allowed_hosts(self) -> frozenset[str]:
        return frozenset({f"127.0.0.1:{self.port}", f"localhost:{self.port}"})

    def _allowed_origins(self) -> frozenset[str]:
        return frozenset({f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"})

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._security_middleware])
        # Static console UI (strict CSP, zero inline scripts/styles).
        app.router.add_get("/", self._serve_html)
        app.router.add_get("/console.js", self._serve_js)
        app.router.add_get("/console.css", self._serve_css)

        # Authenticated local API.
        app.router.add_get("/api/state", self._api_state)
        app.router.add_get("/api/events", self._api_events)
        app.router.add_get("/api/live.jpg", self._api_live_shot)
        app.router.add_get("/api/launcher/shot.jpg", self._api_launcher_shot)
        app.router.add_post("/api/tasks", self._api_tasks)
        app.router.add_post("/api/message", self._api_message)
        app.router.add_post("/api/stop", self._api_stop)
        app.router.add_post("/api/resume", self._api_resume)
        app.router.add_post("/api/approvals/{id}", self._api_approval)
        app.router.add_post("/api/offers/{id}", self._api_offer)
        app.router.add_post("/api/settings", self._api_settings)
        app.router.add_post("/api/launcher/start", self._api_launcher_start)
        app.router.add_post("/api/launcher/stop", self._api_launcher_stop)
        return app

    @web.middleware
    async def _security_middleware(
        self,
        request: web.Request,
        handler: Any,
    ) -> web.StreamResponse:
        # 1. Exact Host check (anti-DNS-rebinding).
        host_hdr = (request.headers.get("Host") or "").strip().lower()
        if host_hdr not in self._allowed_hosts():
            return _apply_security_headers(
                web.json_response({"error": "invalid Host header"}, status=403)
            )

        # 2. Exact Origin check when Origin header is present (anti-CSRF / cross-origin).
        origin_hdr = request.headers.get("Origin")
        if origin_hdr is not None:
            norm_origin = origin_hdr.strip().lower()
            expected_origin = f"http://{host_hdr}"
            if norm_origin not in self._allowed_origins() or norm_origin != expected_origin:
                return _apply_security_headers(
                    web.json_response({"error": "forbidden Origin"}, status=403)
                )

        # 3. Console token required in header on EVERY /api/* route.
        if request.path.startswith("/api/"):
            supplied = request.headers.get(TOKEN_HEADER, "")
            if not supplied or not hmac.compare_digest(supplied, self.token):
                return _apply_security_headers(
                    web.json_response({"error": "invalid or missing console token"}, status=401)
                )

        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            _apply_security_headers(exc)
            raise
        if not resp.prepared:
            _apply_security_headers(resp)
        return resp

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.requested_port)
        await self._site.start()
        assert self._site._server is not None
        self.port = self._site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._stopping = True
        for q in list(self._sse_queues):
            try:
                q.put_nowait({"type": "__close__"})
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait({"type": "__close__"})
                except asyncio.QueueEmpty:
                    pass
        for resp in list(self._sse_responses):
            try:
                await resp.write_eof()
            except Exception:
                pass
        self._sse_responses.clear()
        self._sse_queues.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    # ------------------------------------------------------------------ static UI

    async def _serve_html(self, _request: web.Request) -> web.Response:
        text = (_ASSETS_DIR / "console.html").read_text(encoding="utf-8")
        return web.Response(text=text, content_type="text/html", charset="utf-8")

    async def _serve_js(self, _request: web.Request) -> web.Response:
        text = (_ASSETS_DIR / "console.js").read_text(encoding="utf-8")
        return web.Response(text=text, content_type="application/javascript", charset="utf-8")

    async def _serve_css(self, _request: web.Request) -> web.Response:
        text = (_ASSETS_DIR / "console.css").read_text(encoding="utf-8")
        return web.Response(text=text, content_type="text/css", charset="utf-8")

    # ------------------------------------------------------------------ API handlers

    async def _read_json(self, request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "invalid JSON body"}),
                content_type="application/json",
            ) from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "JSON body must be an object"}),
                content_type="application/json",
            )
        return data

    async def _api_state(self, _request: web.Request) -> web.Response:
        return web.json_response(self.daemon.public_state())

    async def _api_events(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-store",
                "Connection": "keep-alive",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": CSP_HEADER,
            },
        )
        await resp.prepare(request)
        self._sse_responses.add(resp)
        queue = self.daemon.subscribe_events()
        self._sse_queues.add(queue)
        try:
            # Send initial state snapshot right away.
            init_payload = json.dumps({"type": "state", "data": self.daemon.public_state()}, separators=(",", ":"))
            await resp.write(f"event: state\ndata: {init_payload}\n\n".encode("utf-8"))
            while not self._stopping:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    if ev.get("type") == "__close__":
                        break
                    ev_type = str(ev.get("type") or "message")
                    payload = json.dumps(ev, separators=(",", ":"), ensure_ascii=False)
                    await resp.write(f"event: {ev_type}\ndata: {payload}\n\n".encode("utf-8"))
                except TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self._sse_queues.discard(queue)
            self.daemon.unsubscribe_events(queue)
            self._sse_responses.discard(resp)
        return resp

    async def _api_live_shot(self, _request: web.Request) -> web.Response:
        data = self.daemon.latest_screenshot_bytes()
        if not data:
            return web.Response(status=204)
        return web.Response(body=data, content_type="image/jpeg")

    async def _api_launcher_shot(self, _request: web.Request) -> web.Response:
        launcher = self.daemon.launcher
        data = getattr(launcher, "last_screenshot", None) if launcher is not None else None
        if not data:
            return web.Response(status=204)
        return web.Response(body=data, content_type="image/jpeg")

    async def _api_tasks(self, request: web.Request) -> web.Response:
        body = await self._read_json(request)
        text = str(body.get("text") or "")
        try:
            res = self.daemon.submit_user_task(text)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"ok": True, **res})

    async def _api_message(self, request: web.Request) -> web.Response:
        body = await self._read_json(request)
        text = str(body.get("text") or "")
        task_id = body.get("task")
        try:
            self.daemon.send_user_message(text, task_id=str(task_id) if task_id else None)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response({"ok": True})

    async def _api_stop(self, request: web.Request) -> web.Response:
        task_id = None
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict) and body.get("task"):
                    task_id = str(body["task"])
            except Exception:
                pass
        await self.daemon.trigger_stop(task_id=task_id, notify_hub=True)
        return web.json_response({"ok": True, "stopped": True})

    async def _api_resume(self, _request: web.Request) -> web.Response:
        self.daemon.resume()
        return web.json_response({"ok": True, "stopped": False})

    async def _api_approval(self, request: web.Request) -> web.Response:
        ap_id = request.match_info["id"]
        body = await self._read_json(request)
        decision = str(body.get("decision") or "")
        try:
            ok = self.daemon.decide_approval(ap_id, decision)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if not ok:
            return web.json_response({"error": "approval not found or already resolved"}, status=404)
        return web.json_response({"ok": True, "id": ap_id, "decision": decision})

    async def _api_offer(self, request: web.Request) -> web.Response:
        offer_id = request.match_info["id"]
        body = await self._read_json(request)
        decision = str(body.get("decision") or "").lower()
        if decision not in ("accept", "decline"):
            return web.json_response({"error": "decision must be 'accept' or 'decline'"}, status=400)
        ok = self.daemon.decide_offer(offer_id, accept=(decision == "accept"))
        if not ok:
            return web.json_response({"error": "offer not found or cannot be accepted"}, status=404)
        return web.json_response({"ok": True, "id": offer_id, "decision": decision})

    async def _api_settings(self, request: web.Request) -> web.Response:
        body = await self._read_json(request)
        try:
            updated = self.daemon.update_settings(
                accept_ui_tasks=body["accept_ui_tasks"] if "accept_ui_tasks" in body else None,
                hub_url_override=str(body["hub_url_override"]) if "hub_url_override" in body else None,
                kaggle_notebook_url=str(body["kaggle_notebook_url"]) if "kaggle_notebook_url" in body else None,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "settings": updated})

    async def _api_launcher_start(self, _request: web.Request) -> web.Response:
        if self.daemon.state.stopped:
            return web.json_response({"error": "STOP is active; press Resume first"}, status=409)
        launcher = self.daemon.launcher
        if launcher is None:
            return web.json_response({"error": "launcher is not configured"}, status=503)
        try:
            started = launcher.start_background()
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, "started": bool(started), "launcher": launcher.public_state()})

    async def _api_launcher_stop(self, _request: web.Request) -> web.Response:
        launcher = self.daemon.launcher
        if launcher is None:
            return web.json_response({"error": "launcher is not configured"}, status=503)
        await launcher.abort()
        return web.json_response({"ok": True, "launcher": launcher.public_state()})
