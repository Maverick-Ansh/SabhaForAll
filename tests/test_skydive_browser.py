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
from sabha.skydive.hands.browser import AgentBrowser, _snap_point, is_allowed_url, sanitize_download_name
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
    assert "--start-maximized" not in args
    assert "--remote-debugging-port=0" in args
    assert f"--user-data-dir={tmp_path / 'prof'}" in args

    win_args = build_chrome_args(Path("/bin/chrome"), tmp_path / "prof", mode="window")
    assert "--disable-gpu" in win_args
    assert "--start-maximized" in win_args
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
            settle_quiet_s=0.05,
            settle_cap_s=0.5,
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
            settle_quiet_s=0.05,
            settle_cap_s=0.5,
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


# ======================================================================
# 3. Fake-CDP tests for window mode, visible actions, and downloads
# ======================================================================


class _FakeCDPSession:
    """In-memory CDPSession fake recording every CDP command in order."""

    def __init__(self, cdp: "_FakeCDPClient", session_id: str = "S1") -> None:
        self.cdp = cdp
        self.session_id = session_id
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.viewport: tuple[int, int] = (1280, 800)
        self.url = "https://example.com/"
        self.title = "Example"
        self.elements: list[dict[str, Any]] = [
            {
                "id": 1,
                "role": "button",
                "name": "Download",
                "tag": "button",
                "box": [100, 100, 80, 30],
                "value": "",
                "type": "",
                "href": "",
                "state": [],
            },
            {
                "id": 2,
                "role": "textbox",
                "name": "Search",
                "tag": "input",
                "box": [100, 200, 200, 30],
                "value": "",
                "type": "text",
                "href": "",
                "state": [],
            },
            {
                "id": 3,
                "role": "textbox",
                "name": "Password",
                "tag": "input",
                "box": [100, 250, 200, 30],
                "value": "",
                "type": "password",
                "is_password": True,
                "autocomplete": "current-password",
                "href": "",
                "state": [],
            },
            {
                "id": 4,
                "role": "textbox",
                "name": "Code",
                "tag": "input",
                "box": [100, 300, 200, 30],
                "value": "",
                "type": "text",
                "autocomplete": "one-time-code",
                "href": "",
                "state": [],
            },
            {
                "id": 5,
                "role": "textbox",
                "name": "Card",
                "tag": "input",
                "box": [100, 350, 200, 30],
                "value": "",
                "type": "text",
                "autocomplete": "cc-number",
                "href": "",
                "state": [],
            },
        ]
        self.typed_value = ""
        self.readback_override: str | None = None
        self.fail_cursor = False
        self.fail_measure_viewport = False
        self.typing_focused = True
        self.on_click_hook: Any = None
        self.on_insert_text_hook: Any = None
        self.on_navigate_hook: Any = None
        self.mutation_count_fn: Any = None
        self._listeners: dict[str, list[Any]] = {}

    def on(self, method: str, cb: Any):
        self._listeners.setdefault(method, []).append(cb)

        def unsub() -> None:
            lst = self._listeners.get(method)
            if lst and cb in lst:
                lst.remove(cb)

        return unsub

    def emit(self, method: str, params: dict[str, Any]) -> None:
        for cb in list(self._listeners.get(method, ())):
            res = cb(params)
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)

    async def send(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        del timeout
        p = dict(params or {})
        self.sent.append((method, p))
        if method == "Page.captureScreenshot":
            return {"data": "AAAA"}
        if method == "Page.navigate":
            if callable(self.on_navigate_hook):
                self.on_navigate_hook(str(p.get("url") or ""))
            for cb in list(self._listeners.get("Page.loadEventFired", ())):
                cb({})
            return {}
        if method == "Input.insertText":
            self.typed_value += str(p.get("text") or "")
            if callable(self.on_insert_text_hook):
                self.on_insert_text_hook(str(p.get("text") or ""), self.typed_value)
            return {}
        if method == "Input.dispatchMouseEvent":
            if p.get("type") == "mouseReleased" and callable(self.on_click_hook):
                self.on_click_hook()
            return {}
        if method == "Runtime.evaluate":
            expr = str(p.get("expression") or "")
            if "cursor.move(" in expr or "cursor.click(" in expr or "cursor.hide()" in expr:
                if self.fail_cursor:
                    raise CDPCommandError("Runtime.evaluate", -32000, "CSP blocked")
                return {"result": {"value": True}}
            if "markTypingTarget()" in expr:
                return {"result": {"value": True}}
            if "typingTargetFocused()" in expr:
                return {"result": {"value": bool(self.typing_focused)}}
            if "window.__skydive.observe(" in expr:
                vw, vh = self.viewport
                return {
                    "result": {
                        "value": {
                            "elements": [dict(e) for e in self.elements],
                            "viewport": {"w": vw, "h": vh, "dpr": 1, "scroll_x": 0, "scroll_y": 0, "doc_h": 2000},
                            "frames": {"cross_origin": 0},
                        }
                    }
                }
            if "window.innerWidth" in expr and "location.href" in expr:
                if self.fail_measure_viewport:
                    raise CDPCommandError("Runtime.evaluate", -32000, "context gone")
                vw, vh = self.viewport
                return {"result": {"value": {"url": self.url, "title": self.title, "w": vw, "h": vh}}}
            if "window.innerWidth" in expr:
                if self.fail_measure_viewport:
                    raise CDPCommandError("Runtime.evaluate", -32000, "context gone")
                vw, vh = self.viewport
                return {"result": {"value": {"w": vw, "h": vh}}}
            if "window.scrollX" in expr:
                return {"result": {"value": {"url": self.url, "title": self.title, "sx": 0, "sy": 0}}}
            if "mutationCount()" in expr:
                if callable(self.mutation_count_fn):
                    return {"result": {"value": self.mutation_count_fn()}}
                return {"result": {"value": 1}}
            for el in self.elements:
                eid = el["id"]
                if f"describe({eid})" in expr:
                    return {"result": {"value": {**el, "visible": True, "interactive": True}}}
                if f"scrollIntoViewIfNeeded({eid})" in expr:
                    return {"result": {"value": list(el["box"])}}
            if "elementAt(" in expr:
                # Match by y coordinate band against elements' boxes
                for el in self.elements:
                    bx, by, bw, bh = el["box"]
                    cy = by + bh / 2.0
                    if f", {cy}" in expr or f", {int(cy)}" in expr:
                        return {"result": {"value": {**el, "interactive": True}}}
                return {"result": {"value": {**self.elements[0], "interactive": True}}}
            if "focus(" in expr:
                return {"result": {"value": True}}
            if "readValue(" in expr:
                val = self.typed_value if self.readback_override is None else self.readback_override
                return {"result": {"value": val}}
            if "activeElement()" in expr:
                return {"result": {"value": {**self.elements[1], "interactive": True}}}
            return {"result": {"value": None}}
        return {}


class _FakeCDPClient:
    """In-memory browser-level CDPClient fake supporting events and command capture."""

    def __init__(self) -> None:
        self.connected = True
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.session_obj = _FakeCDPSession(self, "S1")
        self.sessions: dict[str, _FakeCDPSession] = {"TGT1": self.session_obj}
        self._next_target_num = 2
        self._callbacks: dict[str, list[Any]] = {}

    def on(self, method: str, cb: Any):
        self._callbacks.setdefault(method, []).append(cb)

        def unsub() -> None:
            lst = self._callbacks.get(method)
            if lst and cb in lst:
                lst.remove(cb)

        return unsub

    def emit(self, method: str, params: dict[str, Any]) -> None:
        for cb in list(self._callbacks.get(method, ())):
            cb(params)

    def clear_session_listeners(self, _sid: str) -> None:
        pass

    async def attach(self, target_id: str, *, timeout: float | None = None) -> _FakeCDPSession:
        del timeout
        sess = self.sessions.get(target_id)
        if sess is None:
            sess = _FakeCDPSession(self, f"S_{target_id}")
            self.sessions[target_id] = sess
        return sess

    async def send(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        del timeout
        p = dict(params or {})
        self.sent.append((method, p))
        if method == "Target.getTargets":
            return {
                "targetInfos": [
                    {"targetId": tid, "type": "page", "url": s.url, "title": s.title}
                    for tid, s in self.sessions.items()
                ]
            }
        if method == "Target.createTarget":
            tid = f"TGT{self._next_target_num}"
            self._next_target_num += 1
            sess = _FakeCDPSession(self, f"S_{tid}")
            sess.url = str(p.get("url") or "about:blank")
            self.sessions[tid] = sess
            return {"targetId": tid}
        return {}

    async def close(self) -> None:
        self.connected = False


async def _make_fake_browser(
    tmp_path: Path,
    *,
    mode: str = "window",
    show_actions: bool = True,
    download_max_mb: int | float = 1024,
    on_download_event: Any = None,
    settle_quiet_s: float = 0.0,
    settle_cap_s: float = 4.0,
    policy: Any = None,
) -> tuple[AgentBrowser, _FakeCDPClient, _FakeCDPSession]:
    b = AgentBrowser(
        profile_dir=tmp_path / "prof",
        downloads_dir=tmp_path / "downloads",
        mode=mode,
        show_actions=show_actions,
        download_max_mb=download_max_mb,
        on_download_event=on_download_event,
        settle_quiet_s=settle_quiet_s,
        settle_cap_s=settle_cap_s,
        policy=policy,
    )
    b.downloads_dir.mkdir(parents=True, exist_ok=True)
    b._browser_generation += 1
    gen = b._browser_generation
    cdp = _FakeCDPClient()
    b._cdp = cdp  # type: ignore[assignment]
    b._browser_unsubs.append(
        cdp.on("Browser.downloadWillBegin", lambda p, g=gen: b._on_download_will_begin(p, generation=g))
    )
    b._browser_unsubs.append(
        cdp.on("Browser.downloadProgress", lambda p, g=gen: b._on_download_progress(p, generation=g))
    )
    tab = b._register_tab("TGT1", url=cdp.session_obj.url, title=cdp.session_obj.title)
    await b._configure_tab(tab)
    b._active_tab = tab.id
    b._started = True
    return b, cdp, cdp.session_obj


def test_window_vs_headless_device_metrics_and_pixel_hash_no_clip_scale(tmp_path: Path):
    async def run() -> None:
        b_win, _cdp_w, sess_w = await _make_fake_browser(tmp_path / "win", mode="window")
        # A visible window gets no emulation at all (real size, real display scale).
        assert [m for m, _p in sess_w.sent if m == "Emulation.setDeviceMetricsOverride"] == []
        assert [m for m, _p in sess_w.sent if m == "Emulation.clearDeviceMetricsOverride"] == ["Emulation.clearDeviceMetricsOverride"]

        b_hl, _cdp_h, sess_h = await _make_fake_browser(tmp_path / "hl", mode="headless")
        metrics_hl = [p for m, p in sess_h.sent if m == "Emulation.setDeviceMetricsOverride"]
        assert metrics_hl == [{"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}]

        # _pixel_hash must never send clip or scale in either mode.
        for b, sess in ((b_win, sess_w), (b_hl, sess_h)):
            sess.sent.clear()
            tab = await b._get_tab("T1")
            digest = await b._pixel_hash(tab)
            assert digest is not None
            shots = [p for m, p in sess.sent if m == "Page.captureScreenshot"]
            assert len(shots) == 1
            assert "clip" not in shots[0]
            assert shots[0] == {"format": "jpeg", "quality": 70, "fromSurface": True}

        await b_win.close()
        await b_hl.close()

    asyncio.run(run())


def test_measured_viewport_for_shot_scroll_and_resize_guard(tmp_path: Path):
    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="window", show_actions=False)
        try:
            sess.viewport = (986, 639)
            obs = await b.observe(shot=True)
            assert obs["viewport"]["w"] == 986 and obs["viewport"]["h"] == 639
            assert obs["shot"]["w"] == 986 and obs["shot"]["h"] == 639

            # Scroll without explicit x/y uses measured viewport (986x639), not default 1280x800.
            sess.sent.clear()
            res_scroll = await b.act({"kind": "scroll", "direction": "down", "amount": 0.5})
            assert res_scroll["status"] == "done"
            wheels = [p for m, p in sess.sent if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
            assert len(wheels) == 1
            assert wheels[0]["x"] == pytest.approx(493.0)
            assert wheels[0]["y"] == pytest.approx(319.5)
            assert wheels[0]["deltaY"] == pytest.approx(319.5)

            # Resize by 2 px is tolerated; resize by > 2 px triggers stale observation guard.
            sess.viewport = (988, 639)
            res_ok = await b.act({"kind": "hover", "id": 1})
            assert res_ok["status"] == "done"

            sess.viewport = (1280, 665)
            for action in (
                {"kind": "click", "id": 1},
                {"kind": "hover", "id": 1},
                {"kind": "type", "id": 2, "text": "hi"},
                {"kind": "drag", "from_x": 10, "from_y": 10, "to_x": 50, "to_y": 50},
                {"kind": "scroll", "x": 100, "y": 100, "dx": 0, "dy": 200},
            ):
                res = await b.act(action)
                assert res["status"] == "failed", action
                assert res["detail"] == "stale observation: the window was resized"
        finally:
            await b.close()

    asyncio.run(run())


def test_window_typing_per_char_chunked_and_cancellable_plus_overlay_hidden_before_shots(tmp_path: Path):
    import time

    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="window", show_actions=True)
        b._cursor_move_wait_s = 0.01  # keep test fast while still exercising wait path
        b._type_char_delay_s = 0.025
        try:
            await b.observe(shot=True)
            # Overlay must be hidden right before Page.captureScreenshot.
            hide_idx = [i for i, (m, p) in enumerate(sess.sent) if m == "Runtime.evaluate" and "cursor.hide()" in str(p.get("expression"))]
            shot_idx = [i for i, (m, _) in enumerate(sess.sent) if m == "Page.captureScreenshot"]
            assert hide_idx and shot_idx and hide_idx[-1] < shot_idx[-1]

            # Short text (<= 80 chars): one code point per Input.insertText call.
            sess.sent.clear()
            sess.typed_value = ""
            res = await b.act({"kind": "type", "id": 2, "text": "hello!"})
            assert res["status"] == "done"
            inserts = [p["text"] for m, p in sess.sent if m == "Input.insertText"]
            assert inserts == ["h", "e", "l", "l", "o", "!"]
            # Cursor moved & clicked with "typing" pill before typing.
            assert any(m == "Runtime.evaluate" and "cursor.move(" in str(p.get("expression")) and '"typing"' in str(p.get("expression")) for m, p in sess.sent)

            # Long text (> 80 chars): chunked so <= 80 insertText calls, full text preserved.
            await b.observe(shot=False)
            sess.sent.clear()
            sess.typed_value = ""
            b._type_char_delay_s = 0.001
            long_text = "abcdefghij" * 20  # 200 chars
            res_long = await b.act({"kind": "type", "id": 2, "text": long_text})
            assert res_long["status"] == "done"
            inserts_long = [p["text"] for m, p in sess.sent if m == "Input.insertText"]
            assert 1 < len(inserts_long) <= 80
            assert "".join(inserts_long) == long_text

            # Cancellation stops promptly mid-typing and leaves no keys pressed.
            await b.observe(shot=False)
            sess.sent.clear()
            sess.typed_value = ""
            b._type_char_delay_s = 0.05
            task = asyncio.create_task(b.act({"kind": "type", "id": 2, "text": "0123456789abcdefghij"}))
            deadline = time.monotonic() + 2.0
            while len([1 for m, _ in sess.sent if m == "Input.insertText"]) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            t_cancel = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert time.monotonic() - t_cancel < 0.5
            typed_so_far = [p["text"] for m, p in sess.sent if m == "Input.insertText"]
            assert 1 <= len(typed_so_far) < 20
            # No stuck keyDown events.
            assert not any(m == "Input.dispatchKeyEvent" for m, _ in sess.sent)

            # Overlay failure (e.g. CSP) must never fail an action.
            await b.observe(shot=False)
            sess.fail_cursor = True
            res_csp = await b.act({"kind": "click", "id": 1})
            assert res_csp["status"] == "done"
        finally:
            await b.close()

    asyncio.run(run())


def test_headless_never_calls_cursor_or_per_char_typing(tmp_path: Path):
    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="headless", show_actions=True)
        try:
            await b.observe(shot=True)
            res_click = await b.act({"kind": "click", "id": 1})
            assert res_click["status"] == "done"
            await b.observe(shot=False)
            res_type = await b.act({"kind": "type", "id": 2, "text": "hello world"})
            assert res_type["status"] == "done"
            res_scroll = await b.act({"kind": "scroll", "direction": "down"})
            assert res_scroll["status"] == "done"

            # Zero cursor calls anywhere in headless mode.
            assert not any(
                m == "Runtime.evaluate" and "cursor." in str(p.get("expression"))
                for m, p in sess.sent
            )
            # Typing sent in one single Input.insertText call.
            inserts = [p["text"] for m, p in sess.sent if m == "Input.insertText"]
            assert inserts == ["hello world"]
        finally:
            await b.close()

    asyncio.run(run())


def test_download_sanitization_collision_reserved_and_rules(tmp_path: Path):
    assert sanitize_download_name("../../dir\\bad:name*?.pdf...") == "bad_name__.pdf"
    assert sanitize_download_name("CON.txt") == "_CON.txt"
    assert sanitize_download_name("nul") == "_nul"
    assert sanitize_download_name("COM1.tar.gz") == "_COM1.tar.gz"
    assert sanitize_download_name("   ...  ") == "download"
    long_san = sanitize_download_name("a" * 200 + ".tar.gz")
    assert len(long_san) <= 150 and long_san.endswith(".gz")
    # Bidi controls and zero-width chars are stripped before all other steps.
    assert sanitize_download_name("report\u202efdp.exe") == "reportfdp.exe"
    assert sanitize_download_name("\ufeff\u200bfoo\u200c\u200d\u2060bar\u2066\u2069.txt\u200e\u200f") == "foobar.txt"

    async def run() -> None:
        events: list[tuple[str, dict[str, Any]]] = []
        b, cdp, sess = await _make_fake_browser(
            tmp_path,
            mode="headless",
            download_max_mb=1,
            on_download_event=lambda ev, rec: events.append((ev, rec)),
        )
        try:
            async def _wait_state(guid: str, want: str) -> dict[str, Any]:
                import time
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    rec = b._lookup_download(guid)
                    if rec is not None and rec["state"] == want:
                        return rec
                    await asyncio.sleep(0.02)
                raise AssertionError(f"download {guid} did not reach state {want!r}")

            # 1. Allowed download is renamed & sanitized; collisions numbered without overwriting.
            (b.downloads_dir / "g1").write_bytes(b"first-file")
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g1", "url": "https://example.com/files/report.pdf?token=secret", "suggestedFilename": "../dir/rep:ort?.pdf", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g1", "totalBytes": 10, "receivedBytes": 10, "state": "completed"})
            await _wait_state("g1", "done")
            assert (b.downloads_dir / "rep_ort_.pdf").read_bytes() == b"first-file"
            assert not (b.downloads_dir / "g1").exists()
            assert events[-1][0] == "download.done"
            assert "token=secret" not in events[-1][1]["url"]

            # Second download with same sanitized name -> "rep_ort_ (1).pdf" (never overwrites).
            (b.downloads_dir / "g2").write_bytes(b"second-file")
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g2", "url": "https://example.com/files/report.pdf", "suggestedFilename": "rep:ort?.pdf", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g2", "totalBytes": 11, "receivedBytes": 11, "state": "completed"})
            await _wait_state("g2", "done")
            assert (b.downloads_dir / "rep_ort_.pdf").read_bytes() == b"first-file"
            assert (b.downloads_dir / "rep_ort_ (1).pdf").read_bytes() == b"second-file"

            # Reserved Windows name -> "_CON.txt".
            (b.downloads_dir / "g3").write_bytes(b"reserved")
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g3", "url": "https://example.com/con.txt", "suggestedFilename": "CON.txt", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g3", "totalBytes": 8, "receivedBytes": 8, "state": "completed"})
            await _wait_state("g3", "done")
            assert (b.downloads_dir / "_CON.txt").read_bytes() == b"reserved"

            # 2. Executable download without approval token is cancelled & blocked (including truncated name & bidi).
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_exe1", "url": "https://example.com/setup.exe", "suggestedFilename": "setup.exe", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_exe1"}) in cdp.sent
            # Chrome's follow-up canceled progress must NOT overwrite blocked state.
            cdp.emit("Browser.downloadProgress", {"guid": "g_exe1", "totalBytes": 0, "receivedBytes": 0, "state": "canceled"})
            rec_exe1 = next(r for r in b.recent_downloads() if r["guid"] == "g_exe1")
            assert rec_exe1["state"] == "blocked" and "approval" in rec_exe1["reason"]

            # Truncation landing on an executable suffix must also be caught.
            trunc_name = ("a" * 146) + ".exe." + ("x" * 160)
            assert sanitize_download_name(trunc_name).endswith(".exe")
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_trunc", "url": "https://example.com/download", "suggestedFilename": trunc_name, "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_trunc"}) in cdp.sent
            assert next(r for r in b.recent_downloads() if r["guid"] == "g_trunc")["state"] == "blocked"

            # Zero-width obfuscated executable name is caught too.
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_zw", "url": "https://example.com/file", "suggestedFilename": "evil.ex\u200be", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_zw"}) in cdp.sent
            assert next(r for r in b.recent_downloads() if r["guid"] == "g_zw")["state"] == "blocked"

            # 3. Single-use task-scoped token: allows 1st exe, blocks 2nd exe in same window, expires after TTL.
            b.allow_executable_download("task_1", seconds=30.0)
            cdp.sent.clear()
            (b.downloads_dir / "g_exe2").write_bytes(b"MZ")
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_exe2", "url": "https://example.com/installer.msi", "suggestedFilename": "installer.msi", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g_exe2", "totalBytes": 2, "receivedBytes": 2, "state": "completed"})
            await _wait_state("g_exe2", "done")
            assert ("Browser.cancelDownload", {"guid": "g_exe2"}) not in cdp.sent
            assert (b.downloads_dir / "installer.msi").read_bytes() == b"MZ"

            # Second exe in the same 30s window is blocked because token is single-use!
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_exe_second", "url": "https://example.com/second.exe", "suggestedFilename": "second.exe", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_exe_second"}) in cdp.sent
            assert next(r for r in b.recent_downloads() if r["guid"] == "g_exe_second")["state"] == "blocked"

            # Expired token is rejected.
            b.allow_executable_download("task_1", seconds=0.06)
            import time
            end = time.monotonic() + 0.12
            while time.monotonic() < end:
                await asyncio.sleep(0.02)
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_exe3", "url": "https://example.com/after.exe", "suggestedFilename": "after.exe", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_exe3"}) in cdp.sent
            rec_exe3 = next(r for r in b.recent_downloads() if r["guid"] == "g_exe3")
            assert rec_exe3["state"] == "blocked"

            # 4. Private-host download is cancelled.
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_priv", "url": "http://192.168.1.1/router.bin", "suggestedFilename": "router.bin", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_priv"}) in cdp.sent
            rec_priv = next(r for r in b.recent_downloads() if r["guid"] == "g_priv")
            assert rec_priv["state"] == "blocked" and "private" in rec_priv["reason"].lower()

            # 5. Size cap (1 MB) cancels on downloadProgress.
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_big", "url": "https://example.com/huge.bin", "suggestedFilename": "huge.bin", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g_big", "totalBytes": 2 * 1024 * 1024, "receivedBytes": 1024, "state": "inProgress"})
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_big"}) in cdp.sent
            rec_big = next(r for r in b.recent_downloads() if r["guid"] == "g_big")
            assert rec_big["state"] == "blocked" and "size limit" in rec_big["reason"]

            # 6. Downloads appear in obs and in act detail when triggered during an action.
            obs = await b.observe(shot=False)
            assert "downloads" in obs
            names_in_obs = [d["name"] for d in obs["downloads"]]
            assert "setup.exe" in names_in_obs

            def _trigger_dl() -> None:
                cdp.emit(
                    "Browser.downloadWillBegin",
                    {"guid": "g_act", "url": "https://example.com/data.csv", "suggestedFilename": "data.csv", "frameId": "TGT1"},
                )

            sess.on_click_hook = _trigger_dl
            res = await b.act({"kind": "click", "id": 1})
            assert res["status"] == "done"
            assert "; download started: data.csv" in res["detail"]

            # 7. Disallowed scheme, concurrency cap (max 3), and low free space (< 2 GiB) cancel downloads.
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_ftp", "url": "ftp://example.com/a.txt", "suggestedFilename": "a.txt", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_ftp"}) in cdp.sent
            assert next(r for r in b.recent_downloads() if r["guid"] == "g_ftp")["state"] == "blocked"

            # Finish g_act first so active count starts at 0, then start 4 concurrent downloads.
            (b.downloads_dir / "g_act").write_bytes(b"hello")
            cdp.emit("Browser.downloadProgress", {"guid": "g_act", "totalBytes": 5, "receivedBytes": 5, "state": "completed"})
            await _wait_state("g_act", "done")
            cdp.sent.clear()
            for idx in range(4):
                cdp.emit(
                    "Browser.downloadWillBegin",
                    {"guid": f"g_conc_{idx}", "url": f"https://example.com/f{idx}.txt", "suggestedFilename": f"f{idx}.txt", "frameId": "TGT1"},
                )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_conc_3"}) in cdp.sent
            assert next(r for r in b.recent_downloads() if r["guid"] == "g_conc_3")["state"] == "blocked"
            for idx in range(3):
                (b.downloads_dir / f"g_conc_{idx}").write_bytes(b"x")
                cdp.emit("Browser.downloadProgress", {"guid": f"g_conc_{idx}", "totalBytes": 1, "receivedBytes": 1, "state": "completed"})
                await _wait_state(f"g_conc_{idx}", "done")

            # Low disk space (< 2 GiB).
            b._downloads_free_bytes = lambda: 500 * 1024 * 1024  # type: ignore[method-assign]
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_lowdisk", "url": "https://example.com/small.txt", "suggestedFilename": "small.txt", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_lowdisk"}) in cdp.sent
            assert next(r for r in b.recent_downloads() if r["guid"] == "g_lowdisk")["state"] == "blocked"
        finally:
            await b.close()

    asyncio.run(run())


def test_exec_download_token_works_across_new_tab(tmp_path: Path):
    """Task-scoped single-use token allows an approved new_tab to download an .exe on the newly opened tab."""

    async def run() -> None:
        b, cdp, _sess = await _make_fake_browser(tmp_path, mode="headless")
        try:
            b.allow_executable_download("task_nt", seconds=30.0)

            orig_attach = cdp.attach

            async def _attach_with_hook(tid: str, *, timeout: float | None = None):
                s = await orig_attach(tid, timeout=timeout)
                if tid != "TGT1":
                    def _on_nav(url: str) -> None:
                        (b.downloads_dir / "g_nt_exe").write_bytes(b"MZ")
                        cdp.emit(
                            "Browser.downloadWillBegin",
                            {"guid": "g_nt_exe", "url": url, "suggestedFilename": "setup.exe", "frameId": tid},
                        )
                        cdp.emit(
                            "Browser.downloadProgress",
                            {"guid": "g_nt_exe", "totalBytes": 2, "receivedBytes": 2, "state": "completed"},
                        )
                    s.on_navigate_hook = _on_nav
                return s

            cdp.attach = _attach_with_hook  # type: ignore[method-assign]
            res = await b.act({"kind": "new_tab", "url": "https://example.com/setup.exe"})
            assert res["status"] == "done"

            import time
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                rec = b._lookup_download("g_nt_exe")
                if rec is not None and rec["state"] == "done":
                    break
                await asyncio.sleep(0.02)
            assert (b.downloads_dir / "setup.exe").read_bytes() == b"MZ"
            # Token was consumed by the first exe download; another exe on T2 is blocked.
            cdp.sent.clear()
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_nt_exe2", "url": "https://example.com/second.exe", "suggestedFilename": "second.exe", "frameId": "TGT2"},
            )
            await asyncio.sleep(0.05)
            assert ("Browser.cancelDownload", {"guid": "g_nt_exe2"}) in cdp.sent
        finally:
            await b.close()

    asyncio.run(run())


def test_cursor_glide_happens_before_validation_and_dispatch(tmp_path: Path):
    """Cursor glide must finish before target resolution/validation, with no awaits before dispatch and ripple after."""

    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="window", show_actions=True)
        b._cursor_move_wait_s = 0.01
        try:
            await b.observe(shot=False)
            sess.sent.clear()
            res = await b.act({"kind": "click", "id": 1})
            assert res["status"] == "done"

            # Locate indices of cursor.move, elementAt, mousePressed, mouseReleased, cursor.click.
            def _idx(pred) -> int:
                for i, item in enumerate(sess.sent):
                    if pred(item):
                        return i
                raise AssertionError("expected event not found")

            i_move = _idx(lambda it: it[0] == "Runtime.evaluate" and "cursor.move(" in str(it[1].get("expression")))
            i_desc = _idx(lambda it: it[0] == "Runtime.evaluate" and "describe(1)" in str(it[1].get("expression")))
            i_elem_at = _idx(lambda it: it[0] == "Runtime.evaluate" and "elementAt(" in str(it[1].get("expression")))
            i_press = _idx(lambda it: it[0] == "Input.dispatchMouseEvent" and it[1].get("type") == "mousePressed")
            i_release = _idx(lambda it: it[0] == "Input.dispatchMouseEvent" and it[1].get("type") == "mouseReleased")
            i_ripple = _idx(lambda it: it[0] == "Runtime.evaluate" and "cursor.click(" in str(it[1].get("expression")))

            assert i_move < i_desc < i_elem_at < i_press < i_release < i_ripple
            # Between elementAt and mousePressed, only mouseMoved (part of _dispatch_click) may appear—no cursor calls!
            between = sess.sent[i_elem_at + 1 : i_press]
            assert all(m == "Input.dispatchMouseEvent" and p.get("type") == "mouseMoved" for m, p in between)
        finally:
            await b.close()

    asyncio.run(run())


def test_visible_typing_focus_abort_sensitive_single_insert_and_submit_mismatch(tmp_path: Path):
    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="window", show_actions=True)
        b._cursor_move_wait_s = 0.0
        b._type_char_delay_s = 0.005
        try:
            await b.observe(shot=False)

            # 1. Focus moves mid-typing -> aborts, sends no further chunks, does NOT press Enter/submit.
            sess.sent.clear()
            sess.typed_value = ""
            sess.typing_focused = True

            def _lose_focus(_chunk: str, typed_so_far: str) -> None:
                if len(typed_so_far) >= 3:
                    sess.typing_focused = False

            sess.on_insert_text_hook = _lose_focus
            res_abort = await b.act({"kind": "type", "id": 2, "text": "abcdefgh", "submit": True})
            assert res_abort["status"] == "failed"
            assert res_abort["detail"] == "focus moved while typing; typed 3 of 8 characters"
            inserts = [p["text"] for m, p in sess.sent if m == "Input.insertText"]
            assert inserts == ["a", "b", "c"]
            assert not any(m == "Input.dispatchKeyEvent" for m, _ in sess.sent)

            # Reset hooks
            sess.on_insert_text_hook = None
            sess.typing_focused = True

            # 2. Password, one-time-code, and cc-* fields are typed in ONE insertText even in window mode.
            for eid, sample in ((3, "hunter2!"), (4, "482910"), (5, "41112222")):
                await b.observe(shot=False)
                sess.sent.clear()
                sess.typed_value = ""
                res_sens = await b.act({"kind": "type", "id": eid, "text": sample})
                assert res_sens["status"] == "done"
                inserts_sens = [p["text"] for m, p in sess.sent if m == "Input.insertText"]
                assert inserts_sens == [sample], f"eid={eid} got {inserts_sens}"

            # 3. Submit with readback mismatch -> fails with field content and does NOT press Enter.
            await b.observe(shot=False)
            sess.sent.clear()
            sess.typed_value = ""
            sess.readback_override = "truncated"
            res_mm = await b.act({"kind": "type", "id": 2, "text": "full query", "submit": True})
            assert res_mm["status"] == "failed"
            assert "truncated" in res_mm["detail"]
            assert not any(m == "Input.dispatchKeyEvent" for m, _ in sess.sent)

            # 4. Without submit, readback mismatch stays a note on a "done" result.
            await b.observe(shot=False)
            sess.sent.clear()
            sess.typed_value = ""
            sess.readback_override = "truncated"
            res_mm_ok = await b.act({"kind": "type", "id": 2, "text": "full query", "submit": False})
            assert res_mm_ok["status"] == "done"
            assert "truncated" in res_mm_ok["detail"]
        finally:
            await b.close()

    asyncio.run(run())


def test_fail_closed_viewport_guard_and_fresh_direction_scroll(tmp_path: Path):
    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="window", show_actions=False)
        try:
            sess.viewport = (1000, 600)
            await b.observe(shot=False)

            # Direction-only scroll measures viewport fresh after resize without failing.
            sess.viewport = (1200, 800)
            sess.sent.clear()
            res_dir = await b.act({"kind": "scroll", "direction": "down", "amount": 0.5})
            assert res_dir["status"] == "done"
            wheels = [p for m, p in sess.sent if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
            assert len(wheels) == 1
            assert wheels[0]["x"] == pytest.approx(600.0)
            assert wheels[0]["y"] == pytest.approx(400.0)
            assert wheels[0]["deltaY"] == pytest.approx(400.0)

            # When viewport cannot be measured, pointer actions with coordinates or id fail closed.
            sess.viewport = (1000, 600)
            await b.observe(shot=False)
            sess.fail_measure_viewport = True
            for action in (
                {"kind": "click", "id": 1},
                {"kind": "click", "x": 120, "y": 115},
                {"kind": "hover", "id": 1},
                {"kind": "drag", "from_x": 10, "from_y": 10, "to_x": 50, "to_y": 50},
                {"kind": "type", "id": 2, "text": "hi"},
                {"kind": "type", "x": 120, "y": 215, "text": "hi"},
                {"kind": "scroll", "x": 100, "y": 100, "dx": 0, "dy": 200},
            ):
                res = await b.act(action)
                assert res["status"] == "failed", action
                assert res["detail"] == "stale observation: could not measure the window"
        finally:
            await b.close()

    asyncio.run(run())


def test_download_bookkeeping_active_registry_close_generation_and_orphans(tmp_path: Path):
    import time

    async def run() -> None:
        events: list[tuple[str, dict[str, Any]]] = []
        b, cdp, _sess = await _make_fake_browser(
            tmp_path,
            mode="headless",
            download_max_mb=0.001,  # ~1048 bytes cap
            on_download_event=lambda ev, rec: events.append((ev, rec)),
        )
        b._download_file_wait_s = 0.25
        b._download_delete_wait_s = 0.3
        try:
            async def _wait_until(pred, timeout: float = 2.0) -> None:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if pred():
                        return
                    await asyncio.sleep(0.02)
                raise AssertionError("timed out waiting for condition")

            # 1. Separate active registry survives 50-record history eviction & counts toward concurrency.
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_long", "url": "https://example.com/long.txt", "suggestedFilename": "long.txt", "frameId": "TGT1"},
            )
            for i in range(55):
                g = f"g_hist_{i}"
                (b.downloads_dir / g).write_bytes(b"ok")
                cdp.emit(
                    "Browser.downloadWillBegin",
                    {"guid": g, "url": f"https://example.com/h{i}.txt", "suggestedFilename": f"h{i}.txt", "frameId": "TGT1"},
                )
                cdp.emit("Browser.downloadProgress", {"guid": g, "totalBytes": 2, "receivedBytes": 2, "state": "completed"})
                await _wait_until(lambda gg=g: (b._lookup_download(gg) or {}).get("state") == "done")

            # g_long was evicted from 50-record history, yet remains in active registry & lookup works!
            assert len(b._downloads) == 50
            assert "g_long" in b._active_downloads
            assert b._lookup_download("g_long") is not None
            # Concurrency limit counts g_long (1 active + 2 more = 3, 4th blocked).
            for j in range(2):
                cdp.emit(
                    "Browser.downloadWillBegin",
                    {"guid": f"g_c{j}", "url": f"https://example.com/c{j}.txt", "suggestedFilename": f"c{j}.txt", "frameId": "TGT1"},
                )
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_c_over", "url": "https://example.com/over.txt", "suggestedFilename": "over.txt", "frameId": "TGT1"},
            )
            assert b._lookup_download("g_c_over")["state"] == "blocked"
            # Cancel g_c0 and g_c1, complete g_long (with delayed file appearance!).
            for j in range(2):
                cdp.emit("Browser.downloadProgress", {"guid": f"g_c{j}", "totalBytes": 0, "receivedBytes": 0, "state": "canceled"})

            cdp.emit("Browser.downloadProgress", {"guid": "g_long", "totalBytes": 4, "receivedBytes": 4, "state": "completed"})
            await asyncio.sleep(0.06)
            (b.downloads_dir / "g_long").write_bytes(b"done")
            await _wait_until(lambda: (b._lookup_download("g_long") or {}).get("state") == "done")
            assert "g_long" not in b._active_downloads
            assert (b.downloads_dir / "long.txt").read_bytes() == b"done"

            # 2. Completion re-checks real file size against cap -> deletes file and marks blocked if over.
            (b.downloads_dir / "g_over_disk").write_bytes(b"X" * 5000)
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_over_disk", "url": "https://example.com/sneaky.txt", "suggestedFilename": "sneaky.txt", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g_over_disk", "totalBytes": 10, "receivedBytes": 10, "state": "completed"})
            await _wait_until(lambda: (b._lookup_download("g_over_disk") or {}).get("state") == "blocked")
            assert not (b.downloads_dir / "g_over_disk").exists()
            assert not (b.downloads_dir / "sneaky.txt").exists()

            # 3. Completion where GUID file never appears -> marks failed.
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_missing", "url": "https://example.com/ghost.txt", "suggestedFilename": "ghost.txt", "frameId": "TGT1"},
            )
            cdp.emit("Browser.downloadProgress", {"guid": "g_missing", "totalBytes": 5, "receivedBytes": 5, "state": "completed"})
            await _wait_until(lambda: (b._lookup_download("g_missing") or {}).get("state") == "failed")
            assert "g_missing" not in b._active_downloads

            # 4. Blocked/canceled record getting late completed/canceled progress deletes both <guid> and <guid>.crdownload.
            cdp.emit(
                "Browser.downloadWillBegin",
                {"guid": "g_blk_late", "url": "https://example.com/bad.exe", "suggestedFilename": "bad.exe", "frameId": "TGT1"},
            )
            await asyncio.sleep(0.04)
            (b.downloads_dir / "g_blk_late").write_bytes(b"MZ")
            (b.downloads_dir / "g_blk_late.crdownload").write_bytes(b"partial")
            cdp.emit("Browser.downloadProgress", {"guid": "g_blk_late", "totalBytes": 2, "receivedBytes": 2, "state": "completed"})
            await _wait_until(
                lambda: not (b.downloads_dir / "g_blk_late").exists()
                and not (b.downloads_dir / "g_blk_late.crdownload").exists()
            )

            # 5. File deletion retries on transient OSError/PermissionError.
            retry_path = b.downloads_dir / "locked_temp"
            retry_path.write_bytes(b"data")
            attempts = {"n": 0}
            orig_unlink = Path.unlink

            def _flaky_unlink(self_p: Path, missing_ok: bool = False) -> None:
                if self_p == retry_path and attempts["n"] < 2:
                    attempts["n"] += 1
                    raise PermissionError("file in use")
                orig_unlink(self_p, missing_ok=missing_ok)

            monkey_orig = Path.unlink
            Path.unlink = _flaky_unlink  # type: ignore[method-assign]
            try:
                await b._delete_file_with_retry(retry_path, timeout=1.0)
            finally:
                Path.unlink = monkey_orig  # type: ignore[method-assign]
            assert attempts["n"] == 2 and not retry_path.exists()

            # 6. Orphan cleanup removes only unowned UUID / UUID.crdownload files, never anything else.
            orphan_uuid = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
            orphan_cr = "11111111-2222-3333-4444-555555555555.crdownload"
            owned_uuid = "99999999-8888-7777-6666-555555555555"
            keep_normal = "important.pdf"
            keep_uuid_pdf = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.pdf"
            for fname in (orphan_uuid, orphan_cr, owned_uuid, keep_normal, keep_uuid_pdf):
                (b.downloads_dir / fname).write_bytes(b"x")
            b._active_downloads[owned_uuid] = {"guid": owned_uuid, "state": "in progress", "name": "owned.txt", "url": "", "bytes": 0, "total": 0, "reason": "", "ts": time.time(), "tab": "T1"}
            b._cleanup_orphan_downloads()
            assert not (b.downloads_dir / orphan_uuid).exists()
            assert not (b.downloads_dir / orphan_cr).exists()
            assert (b.downloads_dir / owned_uuid).exists()
            assert (b.downloads_dir / keep_normal).exists()
            assert (b.downloads_dir / keep_uuid_pdf).exists()

            # 7. close() marks active downloads failed with exact reason, emits download.failed, clears registry,
            #    and ignores events from the previous browser generation.
            events.clear()
            old_gen = b._browser_generation
            await b.close()
            assert b._active_downloads == {}
            failed_evs = [(ev, rec) for ev, rec in events if ev == "download.failed" and rec["guid"] == owned_uuid]
            assert len(failed_evs) == 1
            assert failed_evs[0][1]["reason"] == "the agent Chrome closed during the download"

            # Events tagged with old generation are ignored.
            seq_before = b._download_seq
            b._on_download_will_begin(
                {"guid": "g_stale_gen", "url": "https://example.com/old.txt", "suggestedFilename": "old.txt", "frameId": "TGT1"},
                generation=old_gen,
            )
            assert b._download_seq == seq_before
        finally:
            await b.close()

    asyncio.run(run())


def test_agent_browser_lifecycle_info_states(tmp_path: Path):
    b = AgentBrowser(profile_dir=tmp_path / "prof")
    assert b.lifecycle_info() == {
        "pid": None,
        "reused": False,
        "exit_code": None,
        "process_alive": None,
        "cdp_connected": False,
    }

    class _FakeProc:
        def __init__(self, rc: int | None) -> None:
            self.rc = rc

        def poll(self) -> int | None:
            return self.rc

    class _FakeChrome:
        def __init__(self, pid: int | None, reused: bool, proc: _FakeProc | None) -> None:
            self.pid = pid
            self.reused = reused
            self._proc = proc

        def exit_code(self) -> int | None:
            return None if self._proc is None else self._proc.poll()

    class _FakeCDP:
        def __init__(self, connected: bool) -> None:
            self.connected = connected

    # Owned running process
    b._chrome = _FakeChrome(4242, False, _FakeProc(None))  # type: ignore[assignment]
    b._cdp = _FakeCDP(True)  # type: ignore[assignment]
    assert b.lifecycle_info() == {
        "pid": 4242,
        "reused": False,
        "exit_code": None,
        "process_alive": True,
        "cdp_connected": True,
    }

    # Owned exited with code 0
    b._chrome = _FakeChrome(4242, False, _FakeProc(0))  # type: ignore[assignment]
    b._cdp = _FakeCDP(False)  # type: ignore[assignment]
    assert b.lifecycle_info() == {
        "pid": 4242,
        "reused": False,
        "exit_code": 0,
        "process_alive": False,
        "cdp_connected": False,
    }

    # Reused (not owned)
    b._chrome = _FakeChrome(None, True, None)  # type: ignore[assignment]
    b._cdp = _FakeCDP(False)  # type: ignore[assignment]
    assert b.lifecycle_info() == {
        "pid": None,
        "reused": True,
        "exit_code": None,
        "process_alive": None,
        "cdp_connected": False,
    }


@requires_chrome
def test_observer_plain_div_overlay_identity_and_typing_target_focus(harness: _Harness):
    """Verify overlay uses a plain <div> excluded strictly by identity and typingTargetFocused tracks focus."""

    async def run() -> None:
        await harness.reset_main()
        tab = await harness.browser._get_tab()
        # Show the cursor overlay via observer.js
        moved = await harness.browser._call_observer(tab, 'cursor.move(100, 100, "click")')
        assert moved is True

        # Overlay host must be a plain DIV with a closed shadow root (shadowRoot === null), NOT a custom element.
        info = await harness.browser._eval_json(
            tab,
            """(() => {
              const kids = Array.from(document.documentElement.children);
              const host = kids[kids.length - 1];
              return { tag: host.tagName, openShadow: host.shadowRoot !== null, ariaHidden: host.getAttribute('aria-hidden') };
            })()""",
        )
        assert info == {"tag": "DIV", "openShadow": False, "ariaHidden": "true"}

        # A page-created <skydive-cursor> and page-created <div aria-hidden="true"> must NOT be excluded from observe or MutationObserver!
        mut_before = await harness.browser._call_observer(tab, "mutationCount()")
        await harness.browser._eval_json(
            tab,
            """(() => {
              const fake = document.createElement('skydive-cursor');
              fake.innerHTML = '<button id="fake-overlay-btn">Page Fake Overlay Button</button>';
              document.body.prepend(fake);
              const div = document.createElement('div');
              div.setAttribute('aria-hidden', 'true');
              div.innerHTML = '<button id="page-aria-btn">Page Aria Div Button</button>';
              document.body.prepend(div);
              return true;
            })()""",
        )
        mut_after = await harness.browser._call_observer(tab, "mutationCount()")
        assert mut_after > mut_before

        obs = await harness.browser.observe(shot=False)
        names = {e["name"] for e in obs["elements"]}
        assert "Page Fake Overlay Button" in names
        assert "Page Aria Div Button" in names

        # Moving the real cursor overlay must NOT increment mutationCount.
        mut_before_cursor = await harness.browser._call_observer(tab, "mutationCount()")
        await harness.browser._call_observer(tab, 'cursor.move(200, 200, "hover")')
        mut_after_cursor = await harness.browser._call_observer(tab, "mutationCount()")
        assert mut_after_cursor == mut_before_cursor

        # markTypingTarget / typingTargetFocused tracks activeElement by identity.
        await harness.browser._eval_json(tab, "document.getElementById('unicode-input').focus()")
        assert await harness.browser._call_observer(tab, "markTypingTarget()") is True
        assert await harness.browser._call_observer(tab, "typingTargetFocused()") is True
        await harness.browser._eval_json(tab, "document.getElementById('prefilled-input').focus()")
        assert await harness.browser._call_observer(tab, "typingTargetFocused()") is False

    harness.run(run())


def test_navigate_straight_to_a_file_counts_as_done_when_a_download_starts(tmp_path: Path):
    async def run() -> None:
        b, cdp, sess = await _make_fake_browser(tmp_path)
        try:
            real_send = sess.send

            async def send(method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None):
                if method == "Page.navigate":
                    sess.sent.append((method, dict(params or {})))
                    cdp.emit(
                        "Browser.downloadWillBegin",
                        {"guid": "nav1", "url": "https://example.com/f/data.zip", "suggestedFilename": "data.zip", "frameId": "TGT1"},
                    )
                    return {"frameId": "TGT1", "errorText": "net::ERR_ABORTED"}
                return await real_send(method, params, timeout=timeout)

            sess.send = send  # type: ignore[method-assign]
            tab = await b._get_tab("T1")
            status, detail, err = await b._do_navigate(tab, {"url": "https://example.com/f/data.zip"})
            assert status == "done", (status, detail, err)

            # The same abort with no download is still a failure.
            async def send_plain(method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None):
                if method == "Page.navigate":
                    return {"frameId": "TGT1", "errorText": "net::ERR_ABORTED"}
                return await real_send(method, params, timeout=timeout)

            sess.send = send_plain  # type: ignore[method-assign]
            status, detail, err = await b._do_navigate(tab, {"url": "https://example.com/nothing"})
            assert status == "failed" and "ERR_ABORTED" in err
        finally:
            await b.close()

    asyncio.run(run())


def test_window_mode_maximizes_the_agent_window_once(tmp_path: Path):
    async def run() -> None:
        b, cdp, _sess = await _make_fake_browser(tmp_path)
        try:
            real_send = cdp.send

            async def send(method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None):
                if method == "Browser.getWindowForTarget":
                    cdp.sent.append((method, dict(params or {})))
                    return {"windowId": 7, "bounds": {"windowState": "normal"}}
                return await real_send(method, params, timeout=timeout)

            cdp.send = send  # type: ignore[method-assign]
            await b._maximize_window("TGT1")
            bounds = [p for m, p in cdp.sent if m == "Browser.setWindowBounds"]
            assert bounds == [{"windowId": 7, "bounds": {"windowState": "maximized"}}]

            # A browser that refuses is not an error.
            async def refuse(method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None):
                raise CDPCommandError(method, -32000, "Browser window not found")

            cdp.send = refuse  # type: ignore[method-assign]
            await b._maximize_window("TGT1")
        finally:
            await b.close()

    asyncio.run(run())


def test_settle_waits_for_mutations_to_stop_and_records_settle_ms(tmp_path: Path):
    import time

    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(
            tmp_path,
            mode="headless",
            settle_quiet_s=0.12,
            settle_cap_s=2.0,
        )
        try:
            await b.observe(shot=False)
            # Emit 3 changes during settle, then hold steady.
            seq = iter([10, 11, 12, 13, 13])
            last = {"v": 10}

            def _mc() -> int:
                try:
                    last["v"] = next(seq)
                except StopIteration:
                    pass
                return last["v"]

            sess.mutation_count_fn = _mc
            t0 = time.monotonic()
            res = await b.act({"kind": "click", "id": 1})
            elapsed = time.monotonic() - t0
            assert res["status"] == "done"
            assert last["v"] == 13
            assert isinstance(res.get("settle_ms"), int) and res["settle_ms"] >= 100
            assert elapsed >= 0.12

            # Navigation actions also run the quiet wait after load.
            nav_seq = iter([20, 21, 21])
            nav_last = {"v": 20}

            def _nav_mc() -> int:
                try:
                    nav_last["v"] = next(nav_seq)
                except StopIteration:
                    pass
                return nav_last["v"]

            sess.mutation_count_fn = _nav_mc
            res_nav = await b.act({"kind": "navigate", "url": "https://example.com/next"})
            assert res_nav["status"] == "done"
            assert nav_last["v"] == 21
            assert isinstance(res_nav.get("settle_ms"), int) and res_nav["settle_ms"] >= 100

            # CDP error during settle polling ends the wait quietly without failing the action.
            calls = {"n": 0}

            def _flaky_mc() -> int:
                calls["n"] += 1
                if calls["n"] >= 3:
                    raise CDPCommandError("Runtime.evaluate", -32000, "execution context destroyed")
                return calls["n"]

            await b.observe(shot=False)
            sess.mutation_count_fn = _flaky_mc
            res_err = await b.act({"kind": "click", "id": 1})
            assert res_err["status"] == "done"
            assert isinstance(res_err.get("settle_ms"), int)
        finally:
            await b.close()

    asyncio.run(run())


def test_settle_cap_respected(tmp_path: Path):
    import time

    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(
            tmp_path,
            mode="headless",
            settle_quiet_s=0.5,
            settle_cap_s=0.2,
        )
        try:
            await b.observe(shot=False)
            counter = {"n": 0}

            def _always_changing() -> int:
                counter["n"] += 1
                return counter["n"]

            sess.mutation_count_fn = _always_changing
            t0 = time.monotonic()
            res = await b.act({"kind": "click", "id": 1})
            elapsed = time.monotonic() - t0
            assert res["status"] == "done"
            assert 0.18 <= elapsed < 0.8
            assert isinstance(res.get("settle_ms"), int) and res["settle_ms"] >= 180
        finally:
            await b.close()

    asyncio.run(run())


def test_dialog_opening_ends_settle_immediately(tmp_path: Path):
    import time

    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(
            tmp_path,
            mode="headless",
            settle_quiet_s=2.0,
            settle_cap_s=5.0,
        )
        try:
            await b.observe(shot=False)

            async def _open_dialog_soon() -> None:
                await asyncio.sleep(0.06)
                sess.emit("Page.javascriptDialogOpening", {"type": "alert", "message": "Hi!"})

            opener = asyncio.create_task(_open_dialog_soon())
            t0 = time.monotonic()
            res = await b.act({"kind": "click", "id": 1})
            elapsed = time.monotonic() - t0
            await opener
            assert res["status"] == "done"
            assert res["changed"]["dialog"] is True
            assert elapsed < 0.8, f"dialog should end settle immediately, took {elapsed:.2f}s"
        finally:
            await b.close()

    asyncio.run(run())


def test_hands_side_scroll_capped_at_two_screens(tmp_path: Path):
    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="headless", show_actions=False)
        try:
            sess.viewport = (1000, 600)
            await b.observe(shot=False)

            cases = [
                ({"kind": "scroll", "dx": 0, "dy": 5000}, 0.0, 1200.0),
                ({"kind": "scroll", "dx": 0, "dy": -9999}, 0.0, -1200.0),
                ({"kind": "scroll", "dx": 8000, "dy": 0}, 2000.0, 0.0),
                ({"kind": "scroll", "dx": -8000, "dy": 0}, -2000.0, 0.0),
                ({"kind": "scroll", "direction": "down", "amount": 5.0}, 0.0, 1200.0),
                ({"kind": "scroll", "direction": "up", "amount": 4.0}, 0.0, -1200.0),
                ({"kind": "scroll", "direction": "right", "amount": 3.5}, 2000.0, 0.0),
                ({"kind": "scroll", "direction": "left", "amount": 3.0}, -2000.0, 0.0),
            ]
            for action, exp_dx, exp_dy in cases:
                sess.sent.clear()
                res = await b.act(action)
                assert res["status"] == "done", action
                wheels = [p for m, p in sess.sent if m == "Input.dispatchMouseEvent" and p.get("type") == "mouseWheel"]
                assert len(wheels) == 1
                assert wheels[0]["deltaX"] == pytest.approx(exp_dx), (action, wheels[0])
                assert wheels[0]["deltaY"] == pytest.approx(exp_dy), (action, wheels[0])
        finally:
            await b.close()

    asyncio.run(run())


def test_pace_config_defaults_and_persistence(tmp_path: Path):
    from sabha.skydive.hands.config import HandsConfig

    # Default pace is "fast".
    cfg = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=True)
    assert cfg.pace == "fast"
    assert cfg.settle_quiet_s == pytest.approx(0.2)
    assert cfg.settle_cap_s == pytest.approx(1.5)
    assert cfg.min_action_gap_s == pytest.approx(0.15)

    # Careful preset applies the careful table values.
    raw = json.loads(cfg.config_path.read_text(encoding="utf-8"))
    raw["pace"] = "careful"
    cfg.config_path.write_text(json.dumps(raw), encoding="utf-8")
    careful = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=False)
    assert careful.pace == "careful"
    assert careful.settle_quiet_s == pytest.approx(0.6)
    assert careful.settle_cap_s == pytest.approx(4.0)
    assert careful.min_action_gap_s == pytest.approx(1.2)

    # Explicit overrides win over the preset and persist across save/load.
    careful.settle_quiet_s = 0.0
    careful.settle_cap_s = 2.5
    careful.min_action_gap_s = 0.75
    careful.save()

    reloaded = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=False)
    assert reloaded.pace == "careful"
    assert reloaded.settle_quiet_s == pytest.approx(0.0)
    assert reloaded.settle_cap_s == pytest.approx(2.5)
    assert reloaded.min_action_gap_s == pytest.approx(0.75)

    # Negative values fall back to the active preset ("careful" here).
    raw = json.loads(careful.config_path.read_text(encoding="utf-8"))
    raw["settle_quiet_s"] = -1.0
    raw["settle_cap_s"] = -2.0
    raw["min_action_gap_s"] = -0.5
    careful.config_path.write_text(json.dumps(raw), encoding="utf-8")
    reloaded2 = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=False)
    assert reloaded2.pace == "careful"
    assert reloaded2.settle_quiet_s == pytest.approx(0.6)
    assert reloaded2.settle_cap_s == pytest.approx(4.0)
    assert reloaded2.min_action_gap_s == pytest.approx(1.2)

    # Unknown pace falls back to "fast", and explicit overrides still win.
    raw = json.loads(careful.config_path.read_text(encoding="utf-8"))
    raw["pace"] = "turbo"
    raw["settle_quiet_s"] = 0.35
    raw.pop("settle_cap_s", None)
    raw.pop("min_action_gap_s", None)
    careful.config_path.write_text(json.dumps(raw), encoding="utf-8")
    reloaded3 = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=False)
    assert reloaded3.pace == "fast"
    assert reloaded3.settle_quiet_s == pytest.approx(0.35)
    assert reloaded3.settle_cap_s == pytest.approx(1.5)
    assert reloaded3.min_action_gap_s == pytest.approx(0.15)


def test_fetch_guard_google_account_main_frame_vs_subframe_and_gmail(tmp_path: Path):
    from sabha.skydive.hands.policy import GOOGLE_ACCOUNT_HOSTS, GOOGLE_ACCOUNT_REFUSAL_REASON, Policy

    async def run() -> None:
        # 1. Default policy (allow_gmail=False): all 8 Google account hosts & Gmail blocked on main frame,
        #    subframe documents of accounts.google.com allowed (both same-process child frame & OOPIF target).
        b, cdp, sess = await _make_fake_browser(tmp_path / "default", mode="headless", policy=Policy())
        try:
            for host in sorted(GOOGLE_ACCOUNT_HOSTS):
                sess.sent.clear()
                b.clear_blocked_requests()
                url = f"https://{host}/"
                await b._on_fetch_request_paused(
                    sess,  # type: ignore[arg-type]
                    "TGT1",
                    {"requestId": f"req_{host}", "frameId": "TGT1", "request": {"url": url}},
                )
                assert ("Fetch.failRequest", {"requestId": f"req_{host}", "errorReason": "BlockedByClient"}) in sess.sent
                assert b.blocked_requests == [(url, GOOGLE_ACCOUNT_REFUSAL_REASON)]

            # Subframe document of accounts.google.com (same-process child frameId != TGT1) is allowed!
            sess.sent.clear()
            b.clear_blocked_requests()
            await b._on_fetch_request_paused(
                sess,  # type: ignore[arg-type]
                "TGT1",
                {"requestId": "req_sub", "frameId": "CHILD_FRAME_99", "request": {"url": "https://accounts.google.com/RotateCookiesPage"}},
            )
            assert ("Fetch.continueRequest", {"requestId": "req_sub"}) in sess.sent
            assert b.blocked_requests == []

            # OOPIF iframe target of accounts.google.com (is_iframe_target=True) is also allowed!
            oopif_sess = _FakeCDPSession(cdp, "S_OOPIF")
            await b._on_fetch_request_paused(
                oopif_sess,  # type: ignore[arg-type]
                "OOPIF_TGT",
                {"requestId": "req_oopif", "frameId": "OOPIF_TGT", "request": {"url": "https://accounts.google.com/RotateCookiesPage"}},
                is_iframe_target=True,
            )
            assert ("Fetch.continueRequest", {"requestId": "req_oopif"}) in oopif_sess.sent
            assert b.blocked_requests == []

            # Subframe to loopback is STILL blocked (existing network rules never weakened).
            sess.sent.clear()
            await b._on_fetch_request_paused(
                sess,  # type: ignore[arg-type]
                "TGT1",
                {"requestId": "req_local_sub", "frameId": "CHILD_FRAME_99", "request": {"url": "http://127.0.0.1:47900/"}},
            )
            assert ("Fetch.failRequest", {"requestId": "req_local_sub", "errorReason": "BlockedByClient"}) in sess.sent

            # Gmail blocked on main frame by default, allowed in subframe.
            sess.sent.clear()
            await b._on_fetch_request_paused(
                sess,  # type: ignore[arg-type]
                "TGT1",
                {"requestId": "req_gmail_main", "frameId": "TGT1", "request": {"url": "https://mail.google.com/mail/u/0/"}},
            )
            assert ("Fetch.failRequest", {"requestId": "req_gmail_main", "errorReason": "BlockedByClient"}) in sess.sent

            sess.sent.clear()
            await b._on_fetch_request_paused(
                sess,  # type: ignore[arg-type]
                "TGT1",
                {"requestId": "req_gmail_sub", "frameId": "CHILD_FRAME_99", "request": {"url": "https://mail.google.com/mail/u/0/"}},
            )
            assert ("Fetch.continueRequest", {"requestId": "req_gmail_sub"}) in sess.sent
        finally:
            await b.close()

        # 2. Policy(allow_gmail=True): Gmail main frame is allowed, Google account pages stay blocked.
        b2, _cdp2, sess2 = await _make_fake_browser(tmp_path / "gmail", mode="headless", policy=Policy(allow_gmail=True))
        try:
            sess2.sent.clear()
            await b2._on_fetch_request_paused(
                sess2,  # type: ignore[arg-type]
                "TGT1",
                {"requestId": "req_gmail_ok", "frameId": "TGT1", "request": {"url": "https://mail.google.com/mail/u/0/"}},
            )
            assert ("Fetch.continueRequest", {"requestId": "req_gmail_ok"}) in sess2.sent

            sess2.sent.clear()
            await b2._on_fetch_request_paused(
                sess2,  # type: ignore[arg-type]
                "TGT1",
                {"requestId": "req_acct_still_blocked", "frameId": "TGT1", "request": {"url": "https://accounts.google.com/"}},
            )
            assert ("Fetch.failRequest", {"requestId": "req_acct_still_blocked", "errorReason": "BlockedByClient"}) in sess2.sent
        finally:
            await b2.close()

    asyncio.run(run())


def test_window_screenshot_is_scaled_from_device_pixels_to_css_size():
    import base64
    import io

    from PIL import Image

    from sabha.skydive.hands.browser import _fit_jpeg_b64

    buf = io.BytesIO()
    Image.new("RGB", (1920, 998), (200, 30, 30)).save(buf, format="JPEG")
    big = base64.b64encode(buf.getvalue()).decode("ascii")
    small = _fit_jpeg_b64(big, 1280, 665)
    with Image.open(io.BytesIO(base64.b64decode(small))) as img:
        assert img.size == (1280, 665)

    # Already CSS-sized (100% display): sent as it is.
    buf = io.BytesIO()
    Image.new("RGB", (1280, 665)).save(buf, format="JPEG")
    same = base64.b64encode(buf.getvalue()).decode("ascii")
    assert _fit_jpeg_b64(same, 1280, 665) == same
    # Not an image: unchanged, never an error.
    assert _fit_jpeg_b64("bm90IGFuIGltYWdl", 1280, 665) == "bm90IGFuIGltYWdl"


def test_cut_redundant_screenshots_and_observer_meta_roundtrip(tmp_path: Path):
    """Verify: 0 pre-act screenshots, 0 post-act screenshots when DOM/URL changed,
    truthful changed.pixels when only pixels change, and 0 extra meta eval when observer returns url/title."""
    async def run() -> None:
        b, _cdp, sess = await _make_fake_browser(tmp_path, mode="headless", show_actions=False)
        try:
            mut_count = {"n": 0}
            shot_data = {"b64": "AAAA"}
            orig_send = sess.send

            async def _patched_send(method: str, params=None, timeout=15.0):
                sess.sent.append((method, params or {}))
                if method == "Page.captureScreenshot":
                    return {"data": shot_data["b64"]}
                if method == "Runtime.evaluate":
                    expr = (params or {}).get("expression", "")
                    if "window.__skydive.observe(" in expr:
                        return {
                            "result": {
                                "value": {
                                    "url": "https://example.com/app",
                                    "title": "App Title",
                                    "viewport": {"w": sess.viewport[0], "h": sess.viewport[1]},
                                    "elements": [
                                        {"id": 1, "tag": "button", "role": "button", "name": "Go", "box": [10, 10, 80, 30]},
                                    ],
                                    "frames": [],
                                }
                            }
                        }
                    if "window.__skydive.mutationCount()" in expr:
                        return {"result": {"value": mut_count["n"]}}
                    if "window.__skydive.describe(1)" in expr:
                        return {"result": {"value": {"id": 1, "tag": "button", "role": "button", "name": "Go", "visible": True}}}
                    if "window.__skydive.scrollIntoViewIfNeeded(1)" in expr:
                        return {"result": {"value": [10, 10, 80, 30]}}
                    if "window.__skydive.elementAt(" in expr:
                        return {"result": {"value": {"id": 1, "tag": "button", "role": "button", "name": "Go"}}}
                if method == "Input.dispatchMouseEvent" and (params or {}).get("type") == "mouseReleased":
                    # Simulate a click that mutates the DOM.
                    mut_count["n"] += 1
                # Delegate to original handler without duplicating sess.sent entry.
                sess.sent.pop()
                return await orig_send(method, params, timeout=timeout)

            sess.send = _patched_send  # type: ignore[method-assign]

            # 1. observe(shot=True) uses url/title directly from observer.js (no extra location.href eval)
            #    and captures exactly 1 screenshot.
            sess.sent.clear()
            obs = await b.observe(shot=True)
            assert obs["url"] == "https://example.com/app"
            assert obs["title"] == "App Title"
            shots = [p for m, p in sess.sent if m == "Page.captureScreenshot"]
            assert len(shots) == 1
            meta_evals = [
                p for m, p in sess.sent
                if m == "Runtime.evaluate" and "location.href" in str(p.get("expression", ""))
            ]
            assert meta_evals == [], f"expected 0 extra meta evals, got {meta_evals}"

            # 2. click that mutates DOM: 0 screenshots during act() (no pre-act, no post-act).
            sess.sent.clear()
            res_click = await b.act({"kind": "click", "id": 1})
            assert res_click["status"] == "done"
            assert res_click["changed"]["dom"] is True
            assert res_click["changed"]["pixels"] is False
            shots_during_click = [p for m, p in sess.sent if m == "Page.captureScreenshot"]
            assert shots_during_click == [], f"expected 0 screenshots on DOM-changing click, got {shots_during_click}"

            # 3. observe(shot=True), then scroll with NO DOM change and IDENTICAL image:
            #    0 pre-act screenshots, 1 post-act pixel hash -> changed.pixels == False.
            await b.observe(shot=True)
            sess.sent.clear()
            res_scroll_same = await b.act({"kind": "scroll", "direction": "down", "amount": 0.5})
            assert res_scroll_same["status"] == "done"
            assert res_scroll_same["changed"]["dom"] is False
            assert res_scroll_same["changed"]["pixels"] is False
            shots_scroll_1 = [p for m, p in sess.sent if m == "Page.captureScreenshot"]
            assert len(shots_scroll_1) == 1
            assert shots_scroll_1[0]["quality"] == 70

            # 4. scroll with NO DOM change and DIFFERENT image bytes:
            #    0 pre-act screenshots, 1 post-act pixel hash -> changed.pixels == True.
            shot_data["b64"] = "BBBB"
            sess.sent.clear()
            res_scroll_diff = await b.act({"kind": "scroll", "direction": "down", "amount": 0.5})
            assert res_scroll_diff["status"] == "done"
            assert res_scroll_diff["changed"]["dom"] is False
            assert res_scroll_diff["changed"]["pixels"] is True
            shots_scroll_2 = [p for m, p in sess.sent if m == "Page.captureScreenshot"]
            assert len(shots_scroll_2) == 1
        finally:
            await b.close()

    asyncio.run(run())


def test_fast_settle_returns_promptly_once_quiet(tmp_path: Path):
    import time

    async def run() -> None:
        # AgentBrowser defaults match the "fast" preset (0.2s quiet, 1.5s cap).
        default_b = AgentBrowser(profile_dir=tmp_path / "defaults", mode="headless")
        assert default_b.settle_quiet_s == pytest.approx(0.2)
        assert default_b.settle_cap_s == pytest.approx(1.5)

        b, _cdp, _sess = await _make_fake_browser(tmp_path, mode="headless", show_actions=False)
        try:
            b.settle_quiet_s = 0.2
            b.settle_cap_s = 1.5
            tab = await b._get_tab("T1")
            t0 = time.monotonic()
            settle_ms = await b._wait_for_settle(tab)
            elapsed = time.monotonic() - t0
            assert settle_ms >= 150
            assert elapsed < 0.65, f"fast settle took too long on quiet page: {elapsed:.3f}s"

            # Explicit shorter override returns even faster.
            b.settle_quiet_s = 0.05
            t1 = time.monotonic()
            settle_ms2 = await b._wait_for_settle(tab)
            elapsed2 = time.monotonic() - t1
            assert settle_ms2 >= 35
            assert elapsed2 < 0.35, f"overridden settle took too long: {elapsed2:.3f}s"
        finally:
            await b.close()

    asyncio.run(run())


def test_chained_action_after_a_dom_change_still_checks_pixels(tmp_path: Path):
    """The pre-action pixel hash is reused only when one exists: after an action that changed the DOM (which
    clears it), the next action takes its own, so a scroll chained after typing still reports changed.pixels."""
    from sabha.skydive.hands.browser import AgentBrowser, _TabState

    browser = AgentBrowser(profile_dir=tmp_path / "agent")
    tab = _TabState(id="T1", target_id="t1")
    shots: list[int] = []

    async def fake_eval(t, expr, timeout=3.0):
        return {"url": "https://example.com/", "title": "x", "sx": 0, "sy": 0}

    async def fake_observer(t, call, timeout=3.0):
        return 7  # the DOM does not change

    async def fake_pixel_hash(t, sx=0.0, sy=0.0):
        shots.append(1)
        h = f"h{len(shots)}"  # every screenshot differs: the page scrolled
        t.last_pixel_hash = h
        return h

    browser._eval_json = fake_eval
    browser._call_observer = fake_observer
    browser._pixel_hash = fake_pixel_hash

    async def main():
        tab.last_pixel_hash = None  # cleared by the previous (DOM-changing) action
        before = await browser._snapshot_state(tab)
        assert before["pixels"] == "h1" and len(shots) == 1  # no hash to reuse: one screenshot taken
        changed = await browser._diff_state(tab, before)
        assert changed["pixels"] is True and changed["dom"] is False
        again = await browser._snapshot_state(tab)
        assert again["pixels"] == "h2" and len(shots) == 2  # reused the post-action hash, no new screenshot

    asyncio.run(main())
