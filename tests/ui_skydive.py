"""Headless Chrome (--disable-gpu) UI smoke test for the Skydive tab (web/js/skydive.js + web/css/skydive.css).

Starts a local aiohttp server serving web/ and fake /api/skydive/* + /ws endpoints, opens the app in a
disposable headless Chrome (CPU only, --disable-gpu) over CDP (no playwright needed), and verifies:
  - dark desktop (1440x900) and light phone (390x844) layouts with zero console/page errors
  - laptop connection state toggle + hands hint
  - Enter-to-submit task box, live steps feed, collapsed thought text, readable tool call sentence
  - authenticated screenshot fetch as blob: URL + revoking old blob URLs
  - read-only approval card ("Waiting for your approval on the laptop", zero approve/deny buttons)
  - waiting_user question + answer submission, follow-up message box, big STOP button
  - HTML/XSS escaping of untrusted model and page text

Run:
  python tests/ui_skydive.py
  python -m pytest -q tests/ui_skydive.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

import aiohttp
from aiohttp import web
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sabha.skydive.hands.cdp import CDPClient  # noqa: E402
from sabha.skydive.hands.chrome import find_chrome, read_devtools_active_port  # noqa: E402

TOKEN = "ui-skydive-smoke-tok"
WEB_DIR = ROOT / "web"


def _tiny_png(r: int, g: int, b: int) -> bytes:
    """Valid 4x4 RGB PNG (tiny, stdlib only; Chrome renders any image blob in <img>)."""
    w, h = 4, 4
    raw = b"".join(b"\x00" + bytes([r, g, b]) * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


async def start_mock_hub():
    ws_clients: set[web.WebSocketResponse] = set()
    recorded: dict = {
        "tasks_posted": [],
        "messages_posted": [],
        "stops_posted": [],
        "shot_auth_headers": [],
    }
    state = {
        "connected": False,
        "running": None,
        "model": {"base_url": "http://127.0.0.1:8090/v1", "name": "holo4", "think": "on"},
        "tasks": [],
    }
    shots = {
        "shot_1": _tiny_png(40, 120, 220),
        "shot_2": _tiny_png(60, 200, 110),
    }

    async def broadcast(ev_type: str, data: dict):
        msg = json.dumps({"seq": 0, "ts": time.time(), "type": ev_type, "data": data})
        for ws in list(ws_clients):
            try:
                await ws.send_str(msg)
            except Exception:
                ws_clients.discard(ws)

    def authed(req: web.Request) -> bool:
        hdr = req.headers.get("Authorization", "")
        x = req.headers.get("X-Sabha-Token", "")
        q = req.query.get("token", "")
        return hdr == f"Bearer {TOKEN}" or x == TOKEN or q == TOKEN

    async def api_state(req):
        if not authed(req):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response({
            "app": {"name": "Sabha", "version": "test", "demo": False},
            "system": {"platform": "local", "started_ts": time.time(), "session_limit_s": 3600},
            "models": [], "agents": [], "missions": [], "threads": [], "councils": [], "seq_head": 0,
        })

    async def api_empty(req):
        return web.json_response({})

    async def api_skydive_state(req):
        if not authed(req):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response(state)

    async def api_skydive_tasks(req):
        if not authed(req):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await req.json()
        recorded["tasks_posted"].append(body)
        task = {
            "id": "sk_1",
            "text": body["text"],
            "source": "ui",
            "state": "running",
            "created": time.time(),
            "started": time.time(),
            "ended": 0.0,
            "answer": "",
            "error": "",
            "question": "",
            "actions": 0,
            "steps": 0,
        }
        state["tasks"].insert(0, task)
        state["running"] = task["id"]
        await broadcast("skydive.task", task)
        return web.json_response(task)

    async def api_skydive_message(req):
        if not authed(req):
            return web.json_response({"error": "unauthorized"}, status=401)
        tid = req.match_info["id"]
        body = await req.json()
        recorded["messages_posted"].append((tid, body))
        for t in state["tasks"]:
            if t["id"] == tid:
                t["state"] = "running"
                t["question"] = ""
                await broadcast("skydive.task", t)
                return web.json_response(t)
        return web.json_response({"error": "not found"}, status=404)

    async def api_skydive_stop(req):
        if not authed(req):
            return web.json_response({"error": "unauthorized"}, status=401)
        tid = req.match_info.get("id")
        recorded["stops_posted"].append(tid or "ALL")
        for t in state["tasks"]:
            if tid is None or t["id"] == tid:
                t["state"] = "stopped"
                t["error"] = "stopped by user"
                await broadcast("skydive.task", t)
        state["running"] = None
        return web.json_response({"ok": True})

    async def api_skydive_shot(req):
        if req.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.json_response({"error": "unauthorized"}, status=401)
        sid = req.match_info["id"]
        recorded["shot_auth_headers"].append((sid, req.headers.get("Authorization")))
        data = shots.get(sid)
        if not data:
            return web.Response(status=404)
        return web.Response(body=data, content_type="image/png")

    async def ws_handler(req):
        if not authed(req):
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        ws_clients.add(ws)
        await ws.send_str(json.dumps({
            "type": "hello",
            "seq_head": 0,
            "state": {
                "app": {"name": "Sabha", "version": "test", "demo": False},
                "system": {"platform": "local", "started_ts": time.time(), "session_limit_s": 3600},
                "models": [], "agents": [], "missions": [], "threads": [], "councils": [], "seq_head": 0,
            },
        }))
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        d = json.loads(msg.data)
                    except ValueError:
                        continue
                    if d.get("type") == "ping":
                        await ws.send_str(json.dumps({"type": "pong", "ts": time.time()}))
        finally:
            ws_clients.discard(ws)
        return ws

    async def api_json(payload):
        async def _h(_r):
            return web.json_response(payload)
        return _h

    async def index_page(_r):
        return web.FileResponse(WEB_DIR / "index.html")

    app = web.Application()
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/settings", api_empty)
    app.router.add_get("/api/boot", await api_json({"present": False}))
    app.router.add_get("/api/research", await api_json({"available": False}))
    app.router.add_get("/api/fleet/status", await api_json({"gpus_remote": 0}))
    app.router.add_get("/api/events", await api_json({"events": [], "more": False}))
    app.router.add_get("/api/archive", await api_json({"items": []}))
    app.router.add_get("/api/skydive/state", api_skydive_state)
    app.router.add_post("/api/skydive/tasks", api_skydive_tasks)
    app.router.add_post("/api/skydive/tasks/{id}/message", api_skydive_message)
    app.router.add_post("/api/skydive/tasks/{id}/stop", api_skydive_stop)
    app.router.add_post("/api/skydive/stop", api_skydive_stop)
    app.router.add_get("/api/skydive/shots/{id}.jpg", api_skydive_shot)
    app.router.add_get("/", index_page)
    app.router.add_static("/", WEB_DIR)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port, broadcast, state, recorded


async def run_smoke() -> None:
    chrome = find_chrome()
    assert chrome is not None, "Chrome not installed"
    runner, port, broadcast, state, recorded = await start_mock_hub()
    profile = tempfile.mkdtemp(prefix="sabha_ui_skydive_")
    proc = subprocess.Popen(
        [
            str(chrome),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            "--window-size=1440,900",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cdp: CDPClient | None = None
    try:
        t0 = time.monotonic()
        info = None
        while time.monotonic() - t0 < 15:
            info = read_devtools_active_port(Path(profile))
            if info:
                break
            await asyncio.sleep(0.1)
        assert info is not None, "Chrome did not write DevToolsActivePort"
        dbg_port, _ = info
        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{dbg_port}/json/list") as r:
                targets = await r.json()
        page_ws = next(t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page")
        cdp = CDPClient(page_ws)
        await cdp.connect()
        await cdp.send("Runtime.enable")
        await cdp.send("Page.enable")

        js_errors: list[str] = []

        def on_exc(params, _sid):
            js_errors.append(str(params))

        cdp.on("Runtime.exceptionThrown", on_exc)

        async def eval_js(expr: str):
            res = await cdp.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
            if res.get("exceptionDetails"):
                raise AssertionError(f"JS exception: {res['exceptionDetails']}")
            return res.get("result", {}).get("value")

        async def wait_js(expr: str, timeout: float = 8.0):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                v = await eval_js(expr)
                if v:
                    return v
                await asyncio.sleep(0.1)
            raise AssertionError(f"Timed out waiting for: {expr}")

        # Instrument URL.revokeObjectURL before loading the app so we can assert old blob URLs are revoked.
        await cdp.send(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": (
                    "window.__revokedBlobs = [];"
                    "const _origRevoke = URL.revokeObjectURL.bind(URL);"
                    "URL.revokeObjectURL = (u) => { window.__revokedBlobs.push(u); return _origRevoke(u); };"
                    "try { localStorage.setItem('sabha.theme', 'dark'); } catch (e) {}"
                )
            },
        )

        await cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{port}/#/skydive&token={TOKEN}"})
        await wait_js("document.querySelector('.view.skydive:not([hidden]) .sk-link-label') !== null")
        await wait_js("document.querySelector('.conn-dot.live') !== null")

        # 1. Disconnected state + hands run hint
        conn_text = await eval_js("document.querySelector('.sk-link-label').textContent")
        hint_text = await eval_js("document.querySelector('.sk-link-hint').textContent")
        hint_hidden = await eval_js("document.querySelector('.sk-link-hint').hidden")
        assert conn_text == "Laptop not connected"
        assert "python -m sabha.skydive.hands run" in hint_text and not hint_hidden

        # 2. Live skydive.link event switches to connected and hides hint
        state["connected"] = True
        await broadcast("skydive.link", {"connected": True})
        await wait_js("document.querySelector('.sk-link-label').textContent === 'Laptop connected'")
        assert await eval_js("document.querySelector('.sk-link-hint').hidden") is True

        # 3. Enter-to-submit task with XSS payload in task text
        xss = '<img src=x onerror="window.__xss=1">'
        await eval_js(f"""
            (() => {{
                const ta = document.querySelector('.sk-task-in');
                ta.value = {json.dumps("Open Kaggle and click Run all " + xss)};
                ta.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true, cancelable: true }}));
            }})()
        """)
        await wait_js("document.querySelectorAll('.sk-task-row').length === 1")
        assert len(recorded["tasks_posted"]) == 1

        # 4. Live step with thought (collapsed by default), readable call, screenshot blob #1, and XSS checks
        await broadcast("skydive.step", {
            "task": "sk_1",
            "n": 1,
            "thought": "Thinking carefully " + xss,
            "calls": [{"name": "click", "arguments": json.dumps({"element": "Run all", "x": 500, "y": 50})}],
            "shot_id": "shot_1",
            "url": "https://example.com/" + xss,
            "title": "Demo " + xss,
            "model_s": 1.25,
        })
        await wait_js("document.querySelector('.sk-shot-img:not([hidden])')?.src?.startsWith('blob:')")
        shot1_url = await eval_js("document.querySelector('.sk-shot-img').src")
        call_text = await eval_js("document.querySelector('.sk-step-call').textContent")
        thought_open = await eval_js("document.querySelector('.sk-thought').open")
        assert call_text == 'click "Run all"', call_text
        assert thought_open is False
        assert recorded["shot_auth_headers"][0] == ("shot_1", f"Bearer {TOKEN}")

        # 5. Live action result + step #2 with shot_2 -> old blob URL MUST be revoked!
        await broadcast("skydive.action", {
            "task": "sk_1",
            "n": 1,
            "action": {"kind": "click", "element": "Run all"},
            "result": {"status": "done", "detail": "clicked button 'Run all'"},
        })
        await wait_js("document.querySelector('.sk-res-pill')?.textContent === 'done'")

        await broadcast("skydive.step", {
            "task": "sk_1",
            "n": 2,
            "thought": "Checking result",
            "calls": [{"name": "wait", "arguments": json.dumps({"seconds": 2})}],
            "shot_id": "shot_2",
            "url": "https://example.com/after",
            "title": "After",
            "model_s": 0.9,
        })
        await wait_js(f"document.querySelector('.sk-shot-img').src !== {json.dumps(shot1_url)}")
        revoked = await eval_js("window.__revokedBlobs")
        assert shot1_url in revoked, f"expected old blob URL {shot1_url} to be revoked, got {revoked}"

        # 6. Read-only approval card ("Waiting for your approval on the laptop", zero approve/deny buttons)
        await broadcast("skydive.approval", {
            "id": "ap_1",
            "task": "sk_1",
            "reason": "risky word 'send'",
            "target": "button 'Send' " + xss,
            "url": "https://mail.example.com/" + xss,
            "expires": time.time() + 180,
        })
        await wait_js("document.querySelector('.sk-ap-banner') !== null")
        ap_banner = await eval_js("document.querySelector('.sk-ap-banner').textContent")
        ap_buttons = await eval_js("document.querySelectorAll('.sk-ap-card button').length")
        assert ap_banner == "Waiting for your approval on the laptop"
        assert ap_buttons == 0

        # 7. waiting_user question + answer submission
        state["tasks"][0]["state"] = "waiting_user"
        state["tasks"][0]["question"] = "Which account should I use? " + xss
        await broadcast("skydive.task", state["tasks"][0])
        await wait_js("!document.querySelector('.sk-ask-card').hidden")
        await eval_js("""
            (() => {
                const inp = document.querySelector('.sk-ask-in');
                inp.value = 'Use the personal account';
                inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
            })()
        """)
        await wait_js("document.querySelector('.sk-ask-card').hidden")
        assert recorded["messages_posted"] == [("sk_1", {"text": "Use the personal account"})]

        # 8. Big STOP button posts /api/skydive/stop
        await eval_js("document.querySelector('.sk-stop-all').click()")
        await wait_js("document.querySelector('.sk-dt-head .status').textContent === 'stopped'")
        assert "ALL" in recorded["stops_posted"]

        # 9. Zero XSS execution
        assert await eval_js("window.__xss || false") is False

        # 10. Light theme + phone width (390x844): no horizontal overflow
        await cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True,
        })
        await eval_js("document.documentElement.dataset.theme = 'light'; document.documentElement.dataset.scheme = 'light';")
        await asyncio.sleep(0.25)
        overflow = await eval_js("document.querySelector('.sk-scroll').scrollWidth > window.innerWidth + 2")
        assert overflow is False, "Skydive view overflowed horizontally on 390px phone width"
        assert js_errors == [], f"JS errors during smoke test: {js_errors}"
    finally:
        if cdp is not None:
            await cdp.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)
        await runner.cleanup()


@pytest.mark.skipif(find_chrome() is None, reason="Google Chrome not installed")
def test_skydive_ui_smoke():
    asyncio.run(run_smoke())


if __name__ == "__main__":
    asyncio.run(run_smoke())
    print("UI SKYDIVE SMOKE PASSED")
