"""Tests for Sabha Skydive hands browser engine (cdp, chrome, keys, observer.js, browser.py).

Runs both fast unit/mock tests and real headless Chrome tests (--disable-gpu, temp --user-data-dir)
against local HTML pages served over 127.0.0.1. Chrome tests skip automatically if Chrome is absent.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
import pytest

from sabha.skydive.hands import keys as key_codec
from sabha.skydive.hands.browser import AgentBrowser, _snap_point, is_allowed_url
from sabha.skydive.hands.cdp import (
    CDPClient,
    CDPCommandError,
    CDPDisconnected,
    CDPTimeoutError,
)
from sabha.skydive.hands.chrome import (
    ChromeProcess,
    build_chrome_args,
    find_chrome,
    read_devtools_active_port,
)

PAGES_DIR = Path(__file__).resolve().parent / "skydive_pages"
CHROME_EXE = find_chrome()
requires_chrome = pytest.mark.skipif(CHROME_EXE is None, reason="Google Chrome not installed")


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """Read (width, height) directly from a JPEG SOF marker (stdlib only)."""
    assert data[:2] == b"\xff\xd8", "not a JPEG"
    i = 2
    while i < len(data):
        while i < len(data) and data[i] == 0xFF:
            i += 1
        if i >= len(data):
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        seg_len = struct.unpack(">H", data[i : i + 2])[0]
        if marker in (0xC0, 0xC1, 0xC2):
            height, width = struct.unpack(">HH", data[i + 3 : i + 7])
            return width, height
        i += seg_len
    raise AssertionError("JPEG SOF marker not found")


# ======================================================================
# 1. Unit tests (no Chrome required)
# ======================================================================


def test_keys_named_and_combos():
    enter = key_codec.key_events("Enter")
    assert [e["type"] for e in enter] == ["rawKeyDown", "char", "keyUp"]
    assert enter[0]["key"] == "Enter" and enter[0]["windowsVirtualKeyCode"] == 13
    assert enter[1]["text"] == "\r"

    ctrl_a = key_codec.key_events("Control+A", platform="win32")
    assert [e["type"] for e in ctrl_a] == ["rawKeyDown", "rawKeyDown", "keyUp", "keyUp"]
    assert ctrl_a[1]["key"] == "a"
    assert ctrl_a[1]["code"] == "KeyA"
    assert ctrl_a[1]["modifiers"] == key_codec.MOD_CTRL
    assert ctrl_a[1]["windowsVirtualKeyCode"] == 65

    shift_tab = key_codec.key_events("Shift+Tab")
    assert shift_tab[1]["key"] == "Tab"
    assert shift_tab[1]["modifiers"] == key_codec.MOD_SHIFT

    ctrl_shift_enter = key_codec.key_events("Control+Shift+Enter", platform="win32")
    assert ctrl_shift_enter[2]["key"] == "Enter"
    assert ctrl_shift_enter[2]["modifiers"] == (key_codec.MOD_CTRL | key_codec.MOD_SHIFT)

    for name, expected_vk in [("ArrowDown", 40), ("PageDown", 34), ("F5", 116)]:
        evs = key_codec.key_events(name)
        assert [e["type"] for e in evs] == ["rawKeyDown", "keyUp"]
        assert evs[0]["windowsVirtualKeyCode"] == expected_vk

    meta_k = key_codec.key_events("Meta+K")
    assert meta_k[1]["modifiers"] == key_codec.MOD_META
    assert meta_k[1]["key"] == "k"

    ch_a = key_codec.key_events("a")
    assert [e["type"] for e in ch_a] == ["rawKeyDown", "char", "keyUp"]
    assert ch_a[1]["text"] == "a"


def test_keys_macos_shortcut_mapping():
    for shortcut in ("Control+A", "Control+C", "Control+V", "Control+X", "Control+Z"):
        evs = key_codec.key_events(shortcut, platform="darwin")
        assert evs[0]["key"] == "Meta"
        assert evs[1]["modifiers"] == key_codec.MOD_META
    # Non-ACVXZ shortcuts stay Control on macOS.
    ctrl_k = key_codec.key_events("Control+K", platform="darwin")
    assert ctrl_k[0]["key"] == "Control"
    assert ctrl_k[1]["modifiers"] == key_codec.MOD_CTRL


def test_keys_reject_unknown():
    for bad in ("", "NotAKey", "Control+Bogus", "Bogus+A", "Control+", "+A", "Control+Shift"):
        with pytest.raises(ValueError):
            key_codec.key_events(bad)


def test_chrome_flags_and_safety(tmp_path: Path):
    args = build_chrome_args(Path("/bin/chrome"), tmp_path / "prof", mode="headless")
    assert "--disable-gpu" in args
    assert "--headless=new" in args
    assert "--remote-debugging-port=0" in args
    assert f"--user-data-dir={tmp_path / 'prof'}" in args

    win_args = build_chrome_args(Path("/bin/chrome"), tmp_path / "prof", mode="window")
    assert "--disable-gpu" in win_args
    assert "--headless=new" not in win_args

    with pytest.raises(ValueError):
        build_chrome_args(Path("/bin/chrome"), tmp_path / "prof", mode="bogus")

    # DevToolsActivePort parsing
    (tmp_path / "DevToolsActivePort").write_text("9222\n/devtools/browser/abc-123\n", encoding="utf-8")
    assert read_devtools_active_port(tmp_path) == (9222, "/devtools/browser/abc-123")
    (tmp_path / "DevToolsActivePort").write_text("not-a-port\n/x\n", encoding="utf-8")
    assert read_devtools_active_port(tmp_path) is None


def test_url_allowlist_and_snapping():
    assert is_allowed_url("https://example.com/a")[0]
    assert is_allowed_url("http://127.0.0.1:8080/")[0]
    assert is_allowed_url("about:blank")[0]
    for bad in (
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "chrome://settings",
        "chrome-extension://abc/x.html",
        "devtools://devtools/bundled/inspector.html",
        "data:text/html,<h1>hi</h1>",
        "view-source:https://example.com",
        "",
    ):
        assert not is_allowed_url(bad)[0], f"should block {bad}"

    elems = [{"id": 1, "box": [100, 100, 80, 30]}]
    # Inside box: keep point
    tx, ty, m, snapped = _snap_point(110, 115, elems)
    assert (tx, ty) == (110.0, 115.0) and m["id"] == 1 and not snapped
    # Within 12px outside right edge: snap to center (140, 115)
    tx, ty, m, snapped = _snap_point(188, 115, elems)
    assert (tx, ty) == (140.0, 115.0) and m["id"] == 1 and snapped
    # Beyond 12px: keep raw point, no match
    tx, ty, m, snapped = _snap_point(205, 115, elems)
    assert (tx, ty) == (205.0, 115.0) and m is None and not snapped


def test_cdp_client_protocol_and_disconnect():
    """Verify CDPClient has no Origin header, routes flattened sessions, times out, and fails pending futures on drop."""

    async def run() -> None:
        seen_origin: list[str | None] = []
        drop_socket_event = asyncio.Event()

        async def ws_handler(request: web.Request) -> web.WebSocketResponse:
            seen_origin.append(request.headers.get("Origin"))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                req = json.loads(msg.data)
                cid = req["id"]
                method = req["method"]
                sid = req.get("sessionId")
                if method == "Target.attachToTarget":
                    await ws.send_json({"id": cid, "result": {"sessionId": "S1"}})
                elif method == "Echo":
                    await ws.send_json({"id": cid, "sessionId": sid, "result": {"sid": sid, "ok": True}})
                    await ws.send_json({"method": "Custom.event", "sessionId": sid, "params": {"v": 42}})
                elif method == "FailMe":
                    await ws.send_json({"id": cid, "error": {"code": -32000, "message": "boom"}})
                elif method == "Hang":
                    # Never reply; tests timeout or socket drop
                    if drop_socket_event.is_set():
                        await ws.close()
                        break
            return ws

        app = web.Application()
        app.router.add_get("/devtools/browser/test", ws_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        client = CDPClient(f"ws://127.0.0.1:{port}/devtools/browser/test")
        try:
            await client.connect()
            assert seen_origin == [None], f"Origin header must not be sent, got {seen_origin}"

            sess = await client.attach("T1")
            assert sess.session_id == "S1"

            got_events: list[dict[str, Any]] = []
            sess.on("Custom.event", lambda p: got_events.append(p))
            async with sess.events("Custom.event") as queue:
                res = await sess.send("Echo")
                assert res == {"sid": "S1", "ok": True}
                ev_name, ev_params = await asyncio.wait_for(queue.get(), timeout=1.0)
                assert ev_name == "Custom.event" and ev_params == {"v": 42}
            assert got_events == [{"v": 42}]

            waiter = asyncio.create_task(sess.wait_for_event("Custom.event", timeout=1.0))
            await asyncio.sleep(0.02)
            await sess.send("Echo")
            assert await waiter == {"v": 42}

            with pytest.raises(CDPCommandError, match="boom"):
                await client.send("FailMe")

            with pytest.raises(CDPTimeoutError):
                await client.send("Hang", timeout=0.15)

            drop_socket_event.set()
            with pytest.raises(CDPDisconnected):
                await client.send("Hang", timeout=2.0)
        finally:
            await client.close()
            await runner.cleanup()

    asyncio.run(run())


# ======================================================================
# 2. Real headless Chrome integration tests
# ======================================================================


class _Harness:
    """Starts one local HTTP page server + one headless AgentBrowser (CPU only) in a dedicated event loop."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.loop = asyncio.new_event_loop()
        self.runner: web.AppRunner | None = None
        self.base_url: str = ""
        self.browser: AgentBrowser | None = None

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def start(self) -> None:
        self.run(self._start())

    async def _start(self) -> None:
        app = web.Application()
        app.router.add_static("/", PAGES_DIR, show_index=False)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

        self.browser = AgentBrowser(
            chrome_path=CHROME_EXE,
            profile_dir=self.tmp_path / "chrome-profile",
            mode="headless",
            viewport=(1280, 800),
            downloads_dir=self.tmp_path / "downloads",
            uploads_dir=self.tmp_path / "uploads",
            allow_origins={self.base_url},
        )
        await self.browser.start()

    def close(self) -> None:
        try:
            self.run(self._close())
        finally:
            self.loop.close()

    async def _close(self) -> None:
        if self.browser is not None:
            await self.browser.close()
        if self.runner is not None:
            await self.runner.cleanup()

    async def reset_main(self) -> dict[str, Any]:
        """Close extra tabs, switch to the first tab, navigate to /index.html, and observe."""
        assert self.browser is not None
        tabs = await self.browser.tabs()
        first_id = tabs[0]["id"]
        for t in tabs[1:]:
            await self.browser.act({"kind": "close_tab", "tab": t["id"]})
        await self.browser.act({"kind": "switch_tab", "tab": first_id})
        nav = await self.browser.act({"kind": "navigate", "url": f"{self.base_url}/index.html"})
        assert nav["status"] == "done", nav
        return await self.browser.observe()


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory):
    if CHROME_EXE is None:
        pytest.skip("Google Chrome not installed")
    tmp_path = tmp_path_factory.mktemp("skydive_chrome")
    h = _Harness(tmp_path)
    h.start()
    try:
        yield h
    finally:
        h.close()


def _find_el(obs: dict[str, Any], *, name: str | None = None, tag: str | None = None, elem_type: str | None = None) -> dict[str, Any]:
    for el in obs["elements"]:
        if name is not None and el["name"] != name:
            continue
        if tag is not None and el["tag"] != tag:
            continue
        if elem_type is not None and el["type"] != elem_type:
            continue
        return el
    raise AssertionError(f"Element not found (name={name!r}, tag={tag!r}, type={elem_type!r}) in {obs['elements']}")


@requires_chrome
def test_observe_shadow_iframe_password_and_screenshot(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        assert obs["tab"] == "T1"
        assert obs["viewport"]["w"] == 1280 and obs["viewport"]["h"] == 800
        assert obs["viewport"]["dpr"] == 1
        assert obs["dialog"] is None
        assert obs["frames"] == {"cross_origin": 0}

        # Screenshot JPEG at exact viewport dimensions.
        shot = obs["shot"]
        assert shot is not None
        assert shot["mime"] == "image/jpeg"
        assert shot["w"] == 1280 and shot["h"] == 800
        img_bytes = base64.b64decode(shot["b64"])
        assert _jpeg_size(img_bytes) == (1280, 800)

        # Standard elements, password masking, shadow root elements, and same-origin iframe elements.
        primary = _find_el(obs, name="Primary Action", tag="button")
        assert primary["box"][2] > 0 and primary["box"][3] > 0

        pw = _find_el(obs, name="Secret", tag="input", elem_type="password")
        assert pw["value"] == "•••"

        shadow_btn = _find_el(obs, name="Shadow Run", tag="button")
        shadow_inp = _find_el(obs, name="Shadow Field", tag="input")
        assert shadow_btn["box"][1] > 0 and shadow_inp["box"][1] > 0

        frame_btn = _find_el(obs, name="Iframe Action", tag="button")
        frame_link = _find_el(obs, name="Frame Link", tag="a")
        assert frame_btn["box"][1] > shadow_btn["box"][1]
        assert frame_link["box"][0] > frame_btn["box"][0]

        # Click inside shadow root by id!
        res = await harness.browser.act({"kind": "click", "id": shadow_btn["id"]})
        assert res["status"] == "done" and res["changed"]["dom"]
        tab = await harness.browser._get_tab()
        shadow_status = await harness.browser._eval_json(
            tab,
            "document.getElementById('shadow-host').shadowRoot.getElementById('shadow-status').textContent",
        )
        assert shadow_status == "shadow-clicked"

        # Click inside same-origin iframe by coordinates!
        obs2 = await harness.browser.observe(shot=False)
        frame_btn2 = _find_el(obs2, name="Iframe Action", tag="button")
        fx = frame_btn2["box"][0] + frame_btn2["box"][2] / 2
        fy = frame_btn2["box"][1] + frame_btn2["box"][3] / 2
        res2 = await harness.browser.act({"kind": "click", "x": fx, "y": fy})
        assert res2["status"] == "done" and res2["changed"]["dom"]
        frame_status = await harness.browser._eval_json(
            tab,
            "document.getElementById('child-frame').contentDocument.getElementById('frame-status').textContent",
        )
        assert frame_status == "frame-clicked"

    harness.run(run())


@requires_chrome
def test_click_by_id_and_snapped_coordinates(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        btn = _find_el(obs, name="Primary Action", tag="button")

        # 1. Click by id
        res = await harness.browser.act({"kind": "click", "id": btn["id"]})
        assert res["status"] == "done" and res["changed"]["dom"]
        tab = await harness.browser._get_tab()
        assert await harness.browser._eval_json(tab, "document.getElementById('click-count').textContent") == "1"

        # 2. Click by raw x,y 6px outside the button's right edge -> snaps within 12px!
        obs2 = await harness.browser.observe(shot=False)
        btn2 = _find_el(obs2, name="Primary Action", tag="button")
        bx, by, bw, bh = btn2["box"]
        snap_x = bx + bw + 6
        snap_y = by + bh / 2
        res2 = await harness.browser.act({"kind": "click", "x": snap_x, "y": snap_y})
        assert res2["status"] == "done" and res2["changed"]["dom"]
        assert await harness.browser._eval_json(tab, "document.getElementById('click-count').textContent") == "2"

    harness.run(run())


@requires_chrome
def test_type_unicode_clear_and_keys(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        greeting = _find_el(obs, name="Greeting", tag="input")
        prefilled = _find_el(obs, name="Prefilled", tag="input")
        note = _find_el(obs, name="Order note", tag="input")

        # Unicode typing + readback
        sample = "नमस्ते 日本 ✓"
        res = await harness.browser.act({"kind": "type", "id": greeting["id"], "text": sample})
        assert res["status"] == "done"
        assert "mismatch" not in res["detail"]
        tab = await harness.browser._get_tab()
        assert await harness.browser._eval_json(tab, "document.getElementById('unicode-input').value") == sample

        # Clear + type
        res2 = await harness.browser.act(
            {"kind": "type", "id": prefilled["id"], "text": "Fresh Value", "clear": True}
        )
        assert res2["status"] == "done"
        assert "mismatch" not in res2["detail"]
        assert await harness.browser._eval_json(tab, "document.getElementById('prefilled-input').value") == "Fresh Value"

        # Control+A + Backspace via press
        res_a = await harness.browser.act({"kind": "press", "keys": "Control+A"})
        res_bs = await harness.browser.act({"kind": "press", "keys": "Backspace"})
        assert res_a["status"] == "done" and res_bs["status"] == "done"
        assert await harness.browser._eval_json(tab, "document.getElementById('prefilled-input').value") == ""

        # Tab moves focus to next input (#secret-input)
        res_tab = await harness.browser.act({"kind": "press", "keys": "Tab"})
        assert res_tab["status"] == "done"
        assert await harness.browser._eval_json(tab, "document.activeElement.id") == "secret-input"

        # Enter in form input submits the form
        res_type = await harness.browser.act({"kind": "type", "id": note["id"], "text": "two coffees"})
        assert res_type["status"] == "done"
        res_enter = await harness.browser.act({"kind": "press", "keys": "Enter"})
        assert res_enter["status"] == "done"
        assert await harness.browser._eval_json(tab, "document.getElementById('form-status').textContent") == "submitted:two coffees"

    harness.run(run())


@requires_chrome
def test_scroll_select_drag_and_wait(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        assert obs["viewport"]["scroll_y"] == 0

        # Select option fires both input and change
        sel = _find_el(obs, name="Color", tag="select")
        res_sel = await harness.browser.act({"kind": "select_option", "id": sel["id"], "option": "Blue"})
        assert res_sel["status"] == "done"
        tab = await harness.browser._get_tab()
        assert await harness.browser._eval_json(tab, "document.getElementById('color-select').value") == "b"
        assert await harness.browser._eval_json(tab, "document.getElementById('select-events').textContent") == "input:b,change:b"

        # Drag
        box = await harness.browser._eval_json(
            tab,
            "(() => { const r = document.getElementById('drag-box').getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; })()",
        )
        res_drag = await harness.browser.act(
            {
                "kind": "drag",
                "from_x": box[0] + 20,
                "from_y": box[1] + 20,
                "to_x": box[0] + 180,
                "to_y": box[1] + 20,
            }
        )
        assert res_drag["status"] == "done"
        assert await harness.browser._eval_json(tab, "document.getElementById('drag-result').textContent") == "dragged:160"

        # Wait with until_text
        delayed_btn = _find_el(obs, name="Show Delayed", tag="button")
        await harness.browser.act({"kind": "click", "id": delayed_btn["id"]})
        res_wait = await harness.browser.act({"kind": "wait", "seconds": 3.0, "until_text": "READY_NOW_42"})
        assert res_wait["status"] == "done"

        # Scroll changes scroll_y
        res_scroll = await harness.browser.act({"kind": "scroll", "dx": 0, "dy": 640, "x": 640, "y": 400})
        assert res_scroll["status"] == "done"
        obs_after = await harness.browser.observe(shot=False)
        assert obs_after["viewport"]["scroll_y"] > 0

    harness.run(run())


@requires_chrome
def test_dialogs_alert_and_confirm(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        alert_btn = _find_el(obs, name="Trigger Alert", tag="button")

        res = await harness.browser.act({"kind": "click", "id": alert_btn["id"]})
        assert res["status"] == "done"
        assert res["changed"]["dialog"] is True

        obs_dlg = await harness.browser.observe(shot=False)
        assert obs_dlg["dialog"] == {"type": "alert", "message": "Hello from alert!"}

        res_ok = await harness.browser.act({"kind": "dialog", "accept": True})
        assert res_ok["status"] == "done" and res_ok["changed"]["dialog"] is True
        tab = await harness.browser._get_tab()
        assert await harness.browser._eval_json(tab, "document.getElementById('dialog-result').textContent") == "alert-closed"

        # Confirm dialog -> dismiss
        obs2 = await harness.browser.observe(shot=False)
        confirm_btn = _find_el(obs2, name="Trigger Confirm", tag="button")
        res2 = await harness.browser.act({"kind": "click", "id": confirm_btn["id"]})
        assert res2["status"] == "done" and res2["changed"]["dialog"] is True

        obs_c = await harness.browser.observe(shot=False)
        assert obs_c["dialog"] == {"type": "confirm", "message": "Proceed with action?"}

        res_cancel = await harness.browser.act({"kind": "dialog", "accept": False})
        assert res_cancel["status"] == "done"
        assert await harness.browser._eval_json(tab, "document.getElementById('dialog-result').textContent") == "cancelled"

    harness.run(run())


@requires_chrome
def test_target_blank_adopts_t2_and_tab_switching(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        blank_link = _find_el(obs, name="Open Second Tab", tag="a")

        res = await harness.browser.act({"kind": "click", "id": blank_link["id"]})
        assert res["status"] == "done"
        new_tid = res["changed"]["new_tab"]
        assert new_tid is not None and new_tid.startswith("T")

        tabs = await harness.browser.tabs()
        ids = [t["id"] for t in tabs]
        assert len(ids) == 2 and new_tid in ids

        obs_new = await harness.browser.observe(tab=new_tid, shot=False)
        assert "second.html" in obs_new["url"]
        assert obs_new["title"] == "Second Page"

        # Switch back to T1 and close the adopted tab
        res_sw = await harness.browser.act({"kind": "switch_tab", "tab": "T1"})
        assert res_sw["status"] == "done"
        res_cl = await harness.browser.act({"kind": "close_tab", "tab": new_tid})
        assert res_cl["status"] == "done"
        assert len(await harness.browser.tabs()) == 1

    harness.run(run())


@requires_chrome
def test_page_changed_and_duplicate_click_guards(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()
        mover = _find_el(obs, name="Stable Button", tag="button")
        mx = mover["box"][0] + mover["box"][2] / 2
        my = mover["box"][1] + mover["box"][3] / 2

        # 1. Move button out from under (mx, my) between observe and click -> "page changed"
        tab = await harness.browser._get_tab()
        await harness.browser._eval_json(tab, "document.getElementById('mover-btn').style.left = '260px'")
        res_moved = await harness.browser.act({"kind": "click", "x": mx, "y": my})
        assert res_moved["status"] == "failed"
        assert "page changed" in res_moved["error"].lower()

        # 2. Observe again, then cover the button with a modal -> click by id -> "page changed"
        obs2 = await harness.browser.observe(shot=False)
        mover2 = _find_el(obs2, name="Stable Button", tag="button")
        await harness.browser._eval_json(tab, "document.getElementById('overlay-cover').style.display = 'block'")
        res_covered = await harness.browser.act({"kind": "click", "id": mover2["id"]})
        assert res_covered["status"] == "failed"
        assert "page changed" in res_covered["error"].lower()

        # 3. Uncover, observe, click once (succeeds), click exact same point without observe (refused)
        await harness.browser._eval_json(tab, "document.getElementById('overlay-cover').style.display = 'none'")
        obs3 = await harness.browser.observe(shot=False)
        mover3 = _find_el(obs3, name="Stable Button", tag="button")
        first = await harness.browser.act({"kind": "click", "id": mover3["id"]})
        assert first["status"] == "done"
        second = await harness.browser.act({"kind": "click", "id": mover3["id"]})
        assert second["status"] == "failed"
        assert "duplicate" in second["error"].lower() or "observe" in second["error"].lower()

        # After a fresh observe, clicking the same button succeeds again.
        obs4 = await harness.browser.observe(shot=False)
        mover4 = _find_el(obs4, name="Stable Button", tag="button")
        third = await harness.browser.act({"kind": "click", "id": mover4["id"]})
        assert third["status"] == "done"

    harness.run(run())


@requires_chrome
def test_act_cancellation_releases_mouse(harness: _Harness):
    async def run() -> None:
        await harness.reset_main()
        tab = await harness.browser._get_tab()
        box = await harness.browser._eval_json(
            tab,
            "(() => { const r = document.getElementById('drag-box').getBoundingClientRect(); return [r.left, r.top]; })()",
        )
        # Start a slow 30-step drag and cancel it mid-flight; CancelledError must propagate and mouseReleased must fire.
        task = asyncio.create_task(
            harness.browser.act(
                {
                    "kind": "drag",
                    "from_x": box[0] + 10,
                    "from_y": box[1] + 20,
                    "to_x": box[0] + 200,
                    "to_y": box[1] + 20,
                    "steps": 30,
                }
            )
        )
        await asyncio.sleep(0.15)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The window mouseup listener must have received the cleanup mouseReleased event.
        res_text = await harness.browser._eval_json(tab, "document.getElementById('drag-result').textContent")
        assert res_text.startswith("dragged:")

    harness.run(run())


@requires_chrome
def test_blocked_url_schemes_and_policy_resolve(harness: _Harness):
    async def run() -> None:
        obs = await harness.reset_main()

        for bad_url in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "chrome://settings"):
            res = await harness.browser.act({"kind": "navigate", "url": bad_url})
            assert res["status"] == "failed"
            res_nt = await harness.browser.act({"kind": "new_tab", "url": bad_url})
            assert res_nt["status"] == "failed"

        # Resolve checks: form_submit_text & in_composer
        note = _find_el(obs, name="Order note", tag="input")
        r_form = await harness.browser.resolve({"kind": "type", "id": note["id"], "text": "hi"})
        assert r_form["domain"] == "127.0.0.1"
        assert r_form["tab"] == "T1"
        assert r_form["form_submit_text"] == "Submit Order"
        assert r_form["in_composer"] is False

        composer = _find_el(obs, name="Chat message", tag="div")
        r_comp = await harness.browser.resolve({"kind": "click", "id": composer["id"]})
        assert r_comp["in_composer"] is True
        assert r_comp["target"] is not None and r_comp["target"]["name"] == "Chat message"

        # Resolve by coordinates with snapping (6px outside Primary Action button)
        primary = _find_el(obs, name="Primary Action", tag="button")
        px = primary["box"][0] + primary["box"][2] + 6
        py = primary["box"][1] + primary["box"][3] / 2
        r_xy = await harness.browser.resolve({"kind": "click", "x": px, "y": py})
        assert r_xy["target"] is not None and r_xy["target"]["name"] == "Primary Action"

        # Back / forward / reload
        res_nav = await harness.browser.act({"kind": "navigate", "url": f"{harness.base_url}/second.html"})
        assert res_nav["status"] == "done" and res_nav["changed"]["url"]
        res_back = await harness.browser.act({"kind": "back"})
        assert res_back["status"] == "done" and res_back["changed"]["url"]
        res_fwd = await harness.browser.act({"kind": "forward"})
        assert res_fwd["status"] == "done" and res_fwd["changed"]["url"]
        res_rel = await harness.browser.act({"kind": "reload"})
        assert res_rel["status"] == "done"

    harness.run(run())


@requires_chrome
def test_target_blank_gets_exact_t2_on_fresh_browser(tmp_path: Path):
    """Verify a fresh AgentBrowser adopts a target=_blank popup specifically as 'T2'."""

    async def run() -> None:
        app = web.Application()
        app.router.add_static("/", PAGES_DIR, show_index=False)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        browser = AgentBrowser(
            chrome_path=CHROME_EXE,
            profile_dir=tmp_path / "fresh-prof",
            mode="headless",
            downloads_dir=tmp_path / "dl",
            uploads_dir=tmp_path / "ul",
            allow_origins={base_url},
        )
        try:
            await browser.start()
            await browser.act({"kind": "navigate", "url": f"{base_url}/index.html"})
            obs = await browser.observe(shot=False)
            blank_link = _find_el(obs, name="Open Second Tab", tag="a")
            res = await browser.act({"kind": "click", "id": blank_link["id"]})
            assert res["status"] == "done"
            assert res["changed"]["new_tab"] == "T2"

            # Verify ChromeProcess reuses the live profile without killing it on close().
            reuser = ChromeProcess(profile_dir=tmp_path / "fresh-prof", chrome_path=CHROME_EXE, mode="headless")
            ws_url = await reuser.start()
            assert reuser.reused is True
            assert reuser.pid is None
            assert ws_url.startswith("ws://127.0.0.1:")
            await reuser.close()
            assert browser.is_running
        finally:
            await browser.close()
            await runner.cleanup()

    asyncio.run(run())


class _GuardSession:
    """A CDP session whose Fetch.enable can be made to fail."""

    def __init__(self, fail_fetch: bool) -> None:
        self.session_id = "S1"
        self.fail_fetch = fail_fetch
        self.sent: list[str] = []
        self.listeners = 0

    def on(self, _event: str, _cb: Any):
        self.listeners += 1

        def unsub() -> None:
            self.listeners -= 1

        return unsub

    async def send(self, method: str, params: Any = None, timeout: float | None = None) -> dict:
        self.sent.append(method)
        if method == "Fetch.enable" and self.fail_fetch:
            raise CDPTimeoutError("CDP command Fetch.enable timed out after 10.0s")
        return {}


class _GuardBrowserCDP:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    async def send(self, method: str, params: Any = None, timeout: float | None = None) -> dict:
        self.sent.append((method, params))
        return {}


@pytest.mark.parametrize("target_type", ["page", "iframe"])
def test_a_target_whose_network_guard_fails_never_runs(tmp_path: Path, target_type: str):
    browser = AgentBrowser(profile_dir=tmp_path / "agent")
    browser._cdp = _GuardBrowserCDP()  # type: ignore[assignment]
    session, ready = _GuardSession(fail_fetch=True), asyncio.Event()
    asyncio.run(browser._setup_attached_session(session, "TGT1", target_type, True, ready))  # type: ignore[arg-type]
    assert ready.is_set()
    assert "Runtime.runIfWaitingForDebugger" not in session.sent  # it stays paused: it never loads unguarded
    assert "S1" not in browser._guarded_sessions and session.listeners == 0
    closed = ("Target.closeTarget", {"targetId": "TGT1"}) in browser._cdp.sent  # type: ignore[attr-defined]
    assert closed == (target_type == "page")  # a page is closed; a frame just never resumes
    assert browser.blocked_requests and "network guard did not install" in browser.blocked_requests[-1][1]


def test_a_guarded_target_resumes_and_a_failed_guard_is_retried(tmp_path: Path):
    browser = AgentBrowser(profile_dir=tmp_path / "agent")
    browser._cdp = _GuardBrowserCDP()  # type: ignore[assignment]
    session, ready = _GuardSession(fail_fetch=False), asyncio.Event()
    asyncio.run(browser._setup_attached_session(session, "TGT2", "page", True, ready))  # type: ignore[arg-type]
    assert session.sent[0] == "Fetch.enable" and session.sent[-1] == "Runtime.runIfWaitingForDebugger"
    assert "S1" in browser._guarded_sessions and browser._cdp.sent == []  # type: ignore[attr-defined]

    # A session whose first attempt failed is not marked guarded, so _configure_tab's install tries again.
    retry = _GuardSession(fail_fetch=True)
    browser2 = AgentBrowser(profile_dir=tmp_path / "agent2")
    with pytest.raises(CDPTimeoutError):
        asyncio.run(browser2._install_fetch_guard(retry, "TGT3"))  # type: ignore[arg-type]
    retry.fail_fetch = False
    asyncio.run(browser2._install_fetch_guard(retry, "TGT3"))  # type: ignore[arg-type]
    assert retry.sent.count("Fetch.enable") == 2 and "S1" in browser2._guarded_sessions
