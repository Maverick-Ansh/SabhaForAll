"""Tests for hands/link.py and hands/daemon.py against a fake protocol hub.

Covers:
- Mutual HMAC handshake ok + no Origin header + sealed `status` after `ready`
- Wrong key failure + 5-min URL pause after 3 consecutive auth proof failures
- Tampered frame closes socket; replayed seq closes socket
- Reconnect after socket drop
- Duplicate `act` request id returns cached result without re-executing
- Stale `obs_id` and reused `obs_id` refused with "stale observation"
- `observe` and `act` without task grant (or after `task.end`) refused
- Console `user.task` auto-granted by `client_id`
- UI `task.start` waits for console Accept/Decline (and auto-grants if `accept_ui_tasks=True`)
- Approval flow: approve / deny / expire, with `approval.ask` (`re`, `action_hash`, target/url/reason/expires)
- Target changed after approval refused with "the page changed after approval"
- STOP during a slow `act` cancels it cleanly, releases held input, latches in `state.json`,
  refuses later `observe`/`act` with `status="stopped"`, and survives daemon restart until `resume()`
- Reader stays responsive (hub `ping` answered with `pong`) while an approval waits
- `actions.jsonl` logs actions/decisions/results with no screenshots and redacted password text
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
import pytest

from sabha.skydive import protocol
from sabha.skydive.hands.config import HandsConfig, HandsState
from sabha.skydive.hands.daemon import HandsDaemon
from sabha.skydive.hands.policy import Policy

KEY_HEX = protocol.new_key()
KEY = protocol.parse_key(KEY_HEX)
OTHER_KEY = protocol.parse_key(protocol.new_key())


class FakeBrowser:
    """In-memory browser fake for deterministic link/daemon/approval/STOP testing."""

    def __init__(self) -> None:
        self.is_running = True
        self.chrome_version = "159.0.0.0"
        self.active_tab: str | None = "T1"
        self._tabs: dict[str, bool] = {"T1": True}
        self._next_tab_num = 2
        self.url = "https://example.com/form"
        self.target: dict[str, Any] = {
            "id": 1,
            "tag": "button",
            "role": "button",
            "name": "Send",
            "type": "",
            "href": "",
            "form_submit_text": None,
            "is_password": False,
        }
        self.act_calls: list[dict[str, Any]] = []
        self.slow_act_delay: float = 0.0
        self.slow_act_started = asyncio.Event()
        self.released_on_cancel = False
        self.start_calls: int = 0
        self.close_calls: int = 0
        self.start_delay: float = 0.0
        self.start_error: Exception | None = None

    def kill(self) -> None:
        """Simulate the agent Chrome crashing or its window being closed."""
        self.is_running = False
        self._tabs = {}
        self.active_tab = None

    async def start(self) -> None:
        self.start_calls += 1
        if self.start_delay > 0:
            await asyncio.sleep(self.start_delay)
        if self.start_error is not None:
            raise self.start_error
        self.is_running = True
        tid = f"T{self._next_tab_num}"
        self._next_tab_num += 1
        self.active_tab = tid
        self._tabs = {tid: True}

    async def close(self) -> None:
        self.close_calls += 1
        self.is_running = False
        self._tabs = {}
        self.active_tab = None

    async def observe(self, tab: str | None = None, shot: bool = True, max_elems: int = 150) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError("browser is not running")
        tid = tab or self.active_tab
        if not tid or tid not in self._tabs:
            raise KeyError(f"Unknown agent tab: {tid!r}")
        return {
            "tab": tid,
            "url": self.url,
            "title": "Test Page",
            "viewport": {"w": 1280, "h": 800, "dpr": 1, "scroll_x": 0, "scroll_y": 0, "doc_h": 800},
            "shot": {"mime": "image/jpeg", "b64": "AQID", "w": 1280, "h": 800} if shot else None,
            "elements": [dict(self.target)],
            "tabs": [{"id": tid, "url": self.url, "title": "Test Page", "active": True}],
            "dialog": None,
            "frames": {"cross_origin": 0},
            "ts": 1735400000.0,
        }

    async def resolve(self, action: dict[str, Any]) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError("browser is not running")
        return {
            "url": self.url,
            "domain": "example.com",
            "tab": action.get("tab") or self.active_tab,
            "target": dict(self.target),
            "form_submit_text": self.target.get("form_submit_text"),
            "in_composer": False,
        }

    async def act(self, action: dict[str, Any]) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError("browser is not running")
        self.act_calls.append(dict(action))
        if self.slow_act_delay > 0:
            self.slow_act_started.set()
            try:
                await asyncio.sleep(self.slow_act_delay)
            except asyncio.CancelledError:
                self.released_on_cancel = True
                raise
        return {
            "status": "done",
            "detail": f"did {action.get('kind')}",
            "changed": {"url": False, "title": False, "dom": True, "pixels": True, "new_tab": None, "dialog": False},
            "error": "",
        }


class FakeHub:
    """Real aiohttp WebSocket hub speaking protocol.py's handshake and Channel."""

    def __init__(self, key: bytes = KEY, boot_id: str = "boot-1") -> None:
        self.key = key
        self.boot_id = boot_id
        self.runner: web.AppRunner | None = None
        self.origin: str = ""
        self.session_count = 0
        self.seen_origins: list[str | None] = []
        self.ws: web.WebSocketResponse | None = None
        self.ch: protocol.Channel | None = None
        self.connected_event = asyncio.Event()
        self.disconnected_event = asyncio.Event()
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/api/skydive/link", self._ws_handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"

    async def close(self) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self.runner is not None:
            await self.runner.cleanup()

    async def _ws_handler(self, request: web.Request) -> web.WebSocketResponse:
        self.seen_origins.append(request.headers.get("Origin"))
        ws = web.WebSocketResponse(max_msg_size=protocol.MAX_FRAME)
        await ws.prepare(request)
        try:
            hello_msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
            hello = json.loads(hello_msg.data)
            chal, nh, nb = protocol.hub_challenge(self.key, hello)
            await ws.send_str(json.dumps(chal))

            auth_msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
            if auth_msg.type != aiohttp.WSMsgType.TEXT:
                await ws.close()
                return ws
            ch = protocol.hub_verify(self.key, nh, nb, json.loads(auth_msg.data))
            self.session_count += 1
            self.ws = ws
            self.ch = ch
            await ws.send_str(ch.seal({"t": "ready", "session": f"s{self.session_count}", "boot": self.boot_id}))
            self.disconnected_event.clear()
            self.connected_event.set()

            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    frame = ch.open(msg.data)
                    await self.inbox.put(frame)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                    break
        except Exception:
            await ws.close()
        finally:
            if self.ws is ws:
                self.connected_event.clear()
                self.disconnected_event.set()
        return ws

    async def send(self, frame: dict[str, Any]) -> None:
        assert self.ws is not None and self.ch is not None
        await self.ws.send_str(self.ch.seal(frame))

    async def send_raw(self, text: str) -> None:
        assert self.ws is not None
        await self.ws.send_str(text)

    async def recv_until(self, predicate, timeout: float = 5.0) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            assert remaining > 0, "timed out waiting for expected frame"
            frame = await asyncio.wait_for(self.inbox.get(), timeout=remaining)
            if predicate(frame):
                return frame


def _make_daemon(tmp_path: Path, hub_origin: str, *, key_hex: str = KEY_HEX, browser: FakeBrowser | None = None, **kw) -> HandsDaemon:
    cfg = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=True)
    cfg.set_key_hex(key_hex)
    cfg.hub_url_override = hub_origin
    cfg.save()
    kw.setdefault("min_action_gap_s", 0.0)
    return HandsDaemon(
        cfg,
        browser=browser or FakeBrowser(),
        allow_http_loopback=True,
        use_watcher=False,
        backoff_base_s=0.05,
        backoff_max_s=0.2,
        **kw,
    )


def test_handshake_status_tamper_replay_and_reconnect(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY, boot_id="boot-alpha")
        await hub.start()
        daemon = _make_daemon(tmp_path, hub.origin)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            assert hub.seen_origins == [None], "LinkClient must not send Origin header"

            # First frame after ready must be sealed status with capabilities.
            st = await hub.recv_until(lambda f: f.get("t") == "status")
            assert st["stopped"] is False and st["chrome"] == "up"
            assert st["caps"]["desktop"] is False

            # Tampered frame -> hands close socket and reconnect.
            sealed = hub.ch.seal({"t": "ping"})
            obj = json.loads(sealed)
            obj["t"] = "tampered"
            await hub.send_raw(json.dumps(obj))
            await asyncio.wait_for(hub.disconnected_event.wait(), timeout=3.0)
            await asyncio.wait_for(hub.connected_event.wait(), timeout=3.0)
            assert hub.session_count == 2

            # Replay same frame (duplicate seq) -> hands close socket and reconnect.
            ok_frame = hub.ch.seal({"t": "ping"})
            await hub.send_raw(ok_frame)
            await hub.recv_until(lambda f: f.get("t") == "pong")
            await hub.send_raw(ok_frame)  # replayed seq!
            await asyncio.wait_for(hub.disconnected_event.wait(), timeout=3.0)
            await asyncio.wait_for(hub.connected_event.wait(), timeout=3.0)
            assert hub.session_count == 3

            # Drop socket from hub side -> reconnects cleanly.
            await hub.ws.close()
            await asyncio.wait_for(hub.disconnected_event.wait(), timeout=3.0)
            await asyncio.wait_for(hub.connected_event.wait(), timeout=3.0)
            assert hub.session_count == 4
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_wrong_key_pauses_url_after_3_failures(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(OTHER_KEY, boot_id="evil-box")
        await hub.start()
        daemon = _make_daemon(tmp_path, hub.origin, auth_fail_pause_s=300.0)
        try:
            await daemon.start()
            assert daemon.link is not None
            # Wait until 3 consecutive auth failures trigger the 5-minute pause.
            for _ in range(80):
                if daemon.link.is_url_paused(hub.origin):
                    break
                await asyncio.sleep(0.05)
            assert daemon.link.is_url_paused(hub.origin)
            assert daemon.link.link_state == "auth_failed"
            assert hub.session_count == 0
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_grants_obs_id_cache_and_ui_task_offer(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Next"  # benign button
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)

            # 1. observe & act without grant are refused.
            await hub.send({"id": "obs0", "t": "observe", "task": "t_ungranted", "shot": False})
            err0 = await hub.recv_until(lambda f: f.get("re") == "obs0")
            assert err0["t"] == "error" and "not granted" in err0["error"]

            await hub.send({"id": "act0", "t": "act", "task": "t_ungranted", "obs_id": "o_fake", "action": {"kind": "click", "id": 1}})
            res0 = await hub.recv_until(lambda f: f.get("re") == "act0")
            assert res0["t"] == "result" and res0["status"] == "failed"

            # 2. Console task auto-grants via client_id.
            submitted = daemon.submit_user_task("Click Next")
            ut = await hub.recv_until(lambda f: f.get("t") == "user.task")
            assert ut["client_id"] == submitted["client_id"]

            await hub.send({
                "id": "ts1",
                "t": "task.start",
                "task": {"id": "t1", "text": "Click Next", "origin": "console", "client_id": ut["client_id"]},
            })
            grant1 = await hub.recv_until(lambda f: f.get("re") == "ts1")
            assert grant1["t"] == "task.grant" and grant1["granted"] is True

            # 3. Observe returns fresh obs_id; stale obs_id refused; valid act runs once; duplicate req id cached.
            await hub.send({"id": "obs1", "t": "observe", "task": "t1", "shot": True})
            obs1 = await hub.recv_until(lambda f: f.get("re") == "obs1")
            assert obs1["t"] == "obs" and obs1["obs_id"].startswith("o_")

            await hub.send({"id": "act_stale", "t": "act", "task": "t1", "obs_id": "o_wrong", "action": {"kind": "click", "id": 1}})
            r_stale = await hub.recv_until(lambda f: f.get("re") == "act_stale")
            assert r_stale["status"] == "failed" and "stale observation" in r_stale["error"]

            await hub.send({"id": "act1", "t": "act", "task": "t1", "obs_id": obs1["obs_id"], "action": {"kind": "click", "id": 1}})
            r1 = await hub.recv_until(lambda f: f.get("re") == "act1")
            assert r1["status"] == "done" and len(browser.act_calls) == 1

            # Duplicate request id returns cached result, NEVER re-executes!
            await hub.send({"id": "act1", "t": "act", "task": "t1", "obs_id": obs1["obs_id"], "action": {"kind": "click", "id": 1}})
            r1_dup = await hub.recv_until(lambda f: f.get("re") == "act1")
            assert r1_dup["status"] == "done" and len(browser.act_calls) == 1

            # New request id reusing same obs_id -> refused (one act per observation!).
            await hub.send({"id": "act2", "t": "act", "task": "t1", "obs_id": obs1["obs_id"], "action": {"kind": "click", "id": 1}})
            r2 = await hub.recv_until(lambda f: f.get("re") == "act2")
            assert r2["status"] == "failed" and "stale observation" in r2["error"]

            # task.end drops grant.
            await hub.send({"t": "task.end", "task": "t1", "state": "done"})
            await asyncio.sleep(0.05)
            await hub.send({"id": "obs_after_end", "t": "observe", "task": "t1", "shot": False})
            err_end = await hub.recv_until(lambda f: f.get("re") == "obs_after_end")
            assert err_end["t"] == "error"

            # 4. UI task waits for local Accept in console (accept_ui_tasks is False by default).
            await hub.send({
                "id": "ts_ui",
                "t": "task.start",
                "task": {"id": "t_ui", "text": "UI task", "origin": "ui", "client_id": ""},
            })
            # Wait for pending offer to appear on daemon.
            for _ in range(40):
                if daemon.public_state()["pending_offers"]:
                    break
                await asyncio.sleep(0.02)
            offers = daemon.public_state()["pending_offers"]
            assert len(offers) == 1 and offers[0]["task_id"] == "t_ui"
            assert daemon.decide_offer(offers[0]["id"], accept=True) is True
            grant_ui = await hub.recv_until(lambda f: f.get("re") == "ts_ui")
            assert grant_ui["t"] == "task.grant" and grant_ui["granted"] is True
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_approval_flow_ping_responsive_and_page_changed(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Send"  # risky word -> requires approval!
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, approval_timeout_s=0.5)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            daemon.update_settings(accept_ui_tasks=True)

            await hub.send({"id": "ts", "t": "task.start", "task": {"id": "t_ap", "text": "Send email", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts")

            # A. Approve + ping responsiveness while approval is waiting!
            await hub.send({"id": "o1", "t": "observe", "task": "t_ap", "shot": False})
            o1 = await hub.recv_until(lambda f: f.get("re") == "o1")
            act = {"kind": "click", "id": 1}
            await hub.send({"id": "a_ok", "t": "act", "task": "t_ap", "obs_id": o1["obs_id"], "action": act})

            ask = await hub.recv_until(lambda f: f.get("t") == "approval.ask")
            assert ask["re"] == "a_ok"
            ap = ask["approval"]
            assert ap["action_hash"] == protocol.action_hash(act)
            assert "send" in ap["reason"].lower()

            # Reader MUST stay responsive while approval waits: hub ping gets pong!
            await hub.send({"id": "p1", "t": "ping"})
            pong = await hub.recv_until(lambda f: f.get("t") == "pong")
            assert pong.get("re") == "p1"

            assert daemon.decide_approval(ap["id"], "approve") is True
            done = await hub.recv_until(lambda f: f.get("t") == "approval.done" and f.get("id") == ap["id"])
            assert done["decision"] == "approve"
            res_ok = await hub.recv_until(lambda f: f.get("re") == "a_ok")
            assert res_ok["status"] == "done" and len(browser.act_calls) == 1

            # B. Deny -> status "denied" and act NOT executed.
            await hub.send({"id": "o2", "t": "observe", "task": "t_ap", "shot": False})
            o2 = await hub.recv_until(lambda f: f.get("re") == "o2")
            await hub.send({"id": "a_no", "t": "act", "task": "t_ap", "obs_id": o2["obs_id"], "action": act})
            ask2 = await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == "a_no")
            assert daemon.decide_approval(ask2["approval"]["id"], "deny") is True
            res_no = await hub.recv_until(lambda f: f.get("re") == "a_no")
            assert res_no["status"] == "denied" and len(browser.act_calls) == 1

            # C. Expire (approval_timeout_s=0.5s) -> status "denied", detail "no answer".
            await hub.send({"id": "o3", "t": "observe", "task": "t_ap", "shot": False})
            o3 = await hub.recv_until(lambda f: f.get("re") == "o3")
            await hub.send({"id": "a_exp", "t": "act", "task": "t_ap", "obs_id": o3["obs_id"], "action": act})
            await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == "a_exp")
            res_exp = await hub.recv_until(lambda f: f.get("re") == "a_exp", timeout=3.0)
            assert res_exp["status"] == "denied" and "no answer" in res_exp["detail"]

            # D. Target changed after approval -> refused with "the page changed after approval"!
            await hub.send({"id": "o4", "t": "observe", "task": "t_ap", "shot": False})
            o4 = await hub.recv_until(lambda f: f.get("re") == "o4")
            await hub.send({"id": "a_chg", "t": "act", "task": "t_ap", "obs_id": o4["obs_id"], "action": act})
            ask4 = await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == "a_chg")
            # Mutate the page target BEFORE approving!
            browser.target["name"] = "Wire $10,000"
            assert daemon.decide_approval(ask4["approval"]["id"], "approve") is True
            res_chg = await hub.recv_until(lambda f: f.get("re") == "a_chg")
            assert res_chg["status"] == "failed"
            assert "the page changed after approval" in res_chg["error"].lower()
            assert len(browser.act_calls) == 1
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_stop_cancels_slow_act_persists_across_restart_and_redacts_logs(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target = {
            "id": 2,
            "tag": "input",
            "role": "textbox",
            "name": "Password",
            "type": "password",
            "href": "",
            "form_submit_text": None,
            "is_password": True,
        }
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            daemon.update_settings(accept_ui_tasks=True)

            await hub.send({"id": "ts", "t": "task.start", "task": {"id": "t_s", "text": "Work", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts")

            # Log redaction check: typing secret password (approved) must NEVER write password or shot to actions.jsonl.
            await hub.send({"id": "o_pw", "t": "observe", "task": "t_s", "shot": True})
            o_pw = await hub.recv_until(lambda f: f.get("re") == "o_pw")
            secret_pw = "MyUltraSecretPassword99!"
            await hub.send({"id": "a_pw", "t": "act", "task": "t_s", "obs_id": o_pw["obs_id"], "action": {"kind": "type", "id": 2, "text": secret_pw}})
            ask_pw = await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == "a_pw")
            assert secret_pw not in json.dumps(ask_pw)
            daemon.decide_approval(ask_pw["approval"]["id"], "approve")
            r_pw = await hub.recv_until(lambda f: f.get("re") == "a_pw")
            assert r_pw["status"] == "done"

            log_text = daemon.config.actions_log_path.read_text(encoding="utf-8")
            assert secret_pw not in log_text
            assert "AQID" not in log_text  # screenshot base64 never logged

            # Now test STOP during a slow act!
            browser.target = {"id": 3, "tag": "button", "role": "button", "name": "Slow", "is_password": False}
            browser.slow_act_delay = 5.0
            await hub.send({"id": "o_slow", "t": "observe", "task": "t_s", "shot": False})
            o_slow = await hub.recv_until(lambda f: f.get("re") == "o_slow")
            await hub.send({"id": "a_slow", "t": "act", "task": "t_s", "obs_id": o_slow["obs_id"], "action": {"kind": "click", "id": 3}})
            await asyncio.wait_for(browser.slow_act_started.wait(), timeout=2.0)

            # Send hub STOP while slow act is mid-flight!
            await hub.send({"id": "stop1", "t": "stop", "task": None})
            ack = await hub.recv_until(lambda f: f.get("t") == "stop.ack" and f.get("re") == "stop1")
            assert ack["stopped"] is True
            r_slow = await hub.recv_until(lambda f: f.get("re") == "a_slow")
            assert r_slow["status"] == "stopped"
            assert browser.released_on_cancel is True

            # Subsequent observe & act refused with status="stopped".
            await hub.send({"id": "o_after", "t": "observe", "task": "t_s", "shot": False})
            err_after = await hub.recv_until(lambda f: f.get("re") == "o_after")
            assert err_after.get("status") == "stopped"

            await hub.send({"id": "a_after", "t": "act", "task": "t_s", "obs_id": "o_x", "action": {"kind": "wait", "seconds": 1}})
            res_after = await hub.recv_until(lambda f: f.get("re") == "a_after")
            assert res_after["status"] == "stopped"
        finally:
            await daemon.stop_daemon()

        # Restart a brand-new daemon pointing at the same config dir -> STOP must STILL be latched!
        daemon2 = _make_daemon(tmp_path, hub.origin, browser=FakeBrowser())
        try:
            assert daemon2.state.stopped is True
            assert daemon2.policy.stopped is True
            await daemon2.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            st2 = await hub.recv_until(lambda f: f.get("t") == "status")
            assert st2["stopped"] is True

            # Local resume clears STOP latch.
            daemon2.resume()
            assert daemon2.state.stopped is False
            assert HandsState.load(daemon2.config.state_path).stopped is False
        finally:
            await daemon2.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_model_state_comes_from_the_hub_not_from_connecting(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY, boot_id="boot-model")
        await hub.start()
        daemon = _make_daemon(tmp_path, hub.origin)

        async def settle(want: str) -> None:
            for _ in range(200):
                if daemon.model_state == want:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f"model_state {daemon.model_state!r}, wanted {want!r}")

        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")
            assert daemon.model_state == "unknown"  # connected is not the same as the model being ready
            await hub.send({"t": "model", "state": "loading"})
            await settle("loading")
            task = {"id": "t_m", "text": "x", "state": "running"}
            await hub.send({"t": "task.update", "task": task})
            await asyncio.sleep(0.1)
            assert daemon.model_state == "loading"  # a task waiting for the model is not shown as running
            await hub.send({"t": "model", "state": "ready"})
            await settle("running")
            await hub.send({"t": "task.update", "task": {**task, "state": "done"}})
            await settle("ready")
            await hub.send({"t": "model", "state": "bogus"})
            await asyncio.sleep(0.1)
            assert daemon.model_state == "ready"
            assert daemon.public_state()["connection"]["model"] == "ready"
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_relaunch_on_observe_and_single_relaunch_for_concurrent_observes(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")
            daemon.update_settings(accept_ui_tasks=True)

            await hub.send({"id": "ts", "t": "task.start", "task": {"id": "t_rel", "text": "Browse", "origin": "ui"}})
            grant = await hub.recv_until(lambda f: f.get("re") == "ts")
            assert grant["granted"] is True
            assert daemon.public_state()["browser_restarts"] == 0

            # Initial observe on T1.
            await hub.send({"id": "o0", "t": "observe", "task": "t_rel", "shot": False})
            o0 = await hub.recv_until(lambda f: f.get("re") == "o0")
            assert o0["t"] == "obs" and o0["tab"] == "T1"

            # Kill Chrome; next observe (even referencing old tab T1) relaunches onto the new initial tab.
            browser.kill()
            assert daemon.public_state()["chrome"] == "down"
            await hub.send({"id": "o1", "t": "observe", "task": "t_rel", "tab": "T1", "shot": False})
            o1 = await hub.recv_until(lambda f: f.get("re") == "o1")
            assert o1["t"] == "obs" and o1["tab"] == "T2"
            assert browser.is_running is True
            assert browser.start_calls == 1
            assert browser.close_calls == 1
            assert daemon.public_state()["browser_restarts"] == 1
            assert daemon.public_state()["chrome"] == "up"

            # Kill Chrome again and fire two concurrent observes: lock must ensure only ONE relaunch.
            browser.kill()
            browser.start_delay = 0.08
            await hub.send({"id": "oc1", "t": "observe", "task": "t_rel", "shot": False})
            await hub.send({"id": "oc2", "t": "observe", "task": "t_rel", "shot": False})

            seen: dict[str, dict[str, Any]] = {}
            deadline = time.monotonic() + 5.0
            while len(seen) < 2:
                remaining = deadline - time.monotonic()
                assert remaining > 0, f"timed out waiting for concurrent observes; got {list(seen)}"
                frame = await asyncio.wait_for(hub.inbox.get(), timeout=remaining)
                if frame.get("re") in ("oc1", "oc2"):
                    seen[frame["re"]] = frame

            assert seen["oc1"]["t"] == "obs" and seen["oc1"]["tab"] == "T3"
            assert seen["oc2"]["t"] == "obs" and seen["oc2"]["tab"] == "T3"
            assert browser.start_calls == 2
            assert daemon.public_state()["browser_restarts"] == 2
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_failed_relaunch_returns_clean_error_and_refuses_grant(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Next"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")
            daemon.update_settings(accept_ui_tasks=True)

            await hub.send({"id": "ts1", "t": "task.start", "task": {"id": "t_fail", "text": "Work", "origin": "ui"}})
            g1 = await hub.recv_until(lambda f: f.get("re") == "ts1")
            assert g1["granted"] is True

            await hub.send({"id": "o_init", "t": "observe", "task": "t_fail", "shot": False})
            o_init = await hub.recv_until(lambda f: f.get("re") == "o_init")
            assert o_init["t"] == "obs"

            # Kill Chrome and make relaunch fail.
            browser.kill()
            browser.start_error = RuntimeError("chrome binary missing")

            # observe gets clean error frame.
            await hub.send({"id": "o_fail", "t": "observe", "task": "t_fail", "shot": False})
            err_obs = await hub.recv_until(lambda f: f.get("re") == "o_fail")
            assert err_obs["t"] == "error"
            assert err_obs["error"] == "the agent Chrome could not be started: chrome binary missing"

            # act gets clean failed result frame.
            await hub.send({
                "id": "a_fail",
                "t": "act",
                "task": "t_fail",
                "obs_id": o_init["obs_id"],
                "action": {"kind": "click", "id": 1},
            })
            res_act = await hub.recv_until(lambda f: f.get("re") == "a_fail")
            assert res_act["t"] == "result" and res_act["status"] == "failed"
            assert res_act["error"] == "the agent Chrome could not be started: chrome binary missing"

            # task.start refuses grant cleanly and does NOT leave task granted.
            await hub.send({"id": "ts2", "t": "task.start", "task": {"id": "t_fail2", "text": "Work 2", "origin": "ui"}})
            g2 = await hub.recv_until(lambda f: f.get("re") == "ts2")
            assert g2["t"] == "task.grant" and g2["granted"] is False
            assert g2["reason"] == "the agent Chrome could not be started: chrome binary missing"
            assert "t_fail2" not in daemon._grants
            assert daemon.public_state()["browser_restarts"] == 0

            # Once start succeeds again, task.start relaunches and grants normally.
            browser.start_error = None
            await hub.send({"id": "ts3", "t": "task.start", "task": {"id": "t_ok", "text": "Work 3", "origin": "ui"}})
            g3 = await hub.recv_until(lambda f: f.get("re") == "ts3")
            assert g3["t"] == "task.grant" and g3["granted"] is True
            assert "t_ok" in daemon._grants
            assert daemon.public_state()["browser_restarts"] == 1
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_watchdog_reports_chrome_down_without_relaunching_while_idle(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.05)
        ev_q = daemon.subscribe_events()
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            st_up = await hub.recv_until(lambda f: f.get("t") == "status")
            assert st_up["chrome"] == "up"

            # Drain any startup console events.
            while not ev_q.empty():
                ev_q.get_nowait()

            # Simulate user closing the Chrome window while idle.
            browser.kill()

            # Watchdog must notice and send status chrome="down" to hub and state event to console.
            st_down = await hub.recv_until(lambda f: f.get("t") == "status" and f.get("chrome") == "down", timeout=3.0)
            assert st_down["chrome"] == "down" and st_down["tabs"] == 0

            saw_console_down = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                remaining = max(0.03, deadline - time.monotonic())
                try:
                    ev = await asyncio.wait_for(ev_q.get(), timeout=min(0.1, remaining))
                except TimeoutError:
                    continue
                if ev.get("type") == "state" and ev.get("data", {}).get("chrome") == "down":
                    saw_console_down = True
                    break
            assert saw_console_down is True

            # Wait across several watchdog intervals while idle: Chrome must NOT be relaunched.
            idle_until = time.monotonic() + 0.25
            while time.monotonic() < idle_until:
                await asyncio.sleep(0.05)
            assert browser.start_calls == 0
            assert browser.is_running is False
            assert daemon.public_state()["browser_restarts"] == 0
        finally:
            daemon.unsubscribe_events(ev_q)
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_act_with_pre_relaunch_obs_id_is_refused(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Next"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")
            daemon.update_settings(accept_ui_tasks=True)

            await hub.send({"id": "ts", "t": "task.start", "task": {"id": "t_obs", "text": "Click", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts")

            # Observe before Chrome dies.
            await hub.send({"id": "o1", "t": "observe", "task": "t_obs", "shot": False})
            o1 = await hub.recv_until(lambda f: f.get("re") == "o1")
            pre_obs_id = o1["obs_id"]

            # Kill Chrome, then send an act carrying the pre-relaunch obs_id.
            # Act relaunches Chrome, clears obs_id cache, and refuses with "stale observation".
            browser.kill()
            await hub.send({
                "id": "a_stale",
                "t": "act",
                "task": "t_obs",
                "obs_id": pre_obs_id,
                "action": {"kind": "click", "id": 1},
            })
            r_stale = await hub.recv_until(lambda f: f.get("re") == "a_stale")
            assert r_stale["t"] == "result" and r_stale["status"] == "failed"
            assert "stale observation" in r_stale["error"]
            assert browser.is_running is True
            assert browser.start_calls == 1
            assert len(browser.act_calls) == 0

            # A fresh observe on the relaunched Chrome allows the next act to succeed.
            await hub.send({"id": "o2", "t": "observe", "task": "t_obs", "shot": False})
            o2 = await hub.recv_until(lambda f: f.get("re") == "o2")
            assert o2["t"] == "obs" and o2["tab"] == "T2"

            await hub.send({
                "id": "a_ok",
                "t": "act",
                "task": "t_obs",
                "obs_id": o2["obs_id"],
                "action": {"kind": "click", "id": 1},
            })
            r_ok = await hub.recv_until(lambda f: f.get("re") == "a_ok")
            assert r_ok["status"] == "done" and len(browser.act_calls) == 1
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_no_relaunch_under_stop_or_unmanaged_browser(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Next"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")
            daemon.update_settings(accept_ui_tasks=True)

            await hub.send({"id": "ts", "t": "task.start", "task": {"id": "t_st", "text": "Work", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts")
            await hub.send({"id": "o1", "t": "observe", "task": "t_st", "shot": False})
            o1 = await hub.recv_until(lambda f: f.get("re") == "o1")

            # Latch STOP and kill Chrome.
            await daemon.trigger_stop()
            browser.kill()

            await hub.send({"id": "o_stop", "t": "observe", "task": "t_st", "shot": False})
            e_stop = await hub.recv_until(lambda f: f.get("re") == "o_stop")
            assert e_stop["t"] == "error" and e_stop.get("status") == "stopped"

            await hub.send({
                "id": "a_stop",
                "t": "act",
                "task": "t_st",
                "obs_id": o1["obs_id"],
                "action": {"kind": "click", "id": 1},
            })
            r_stop = await hub.recv_until(lambda f: f.get("re") == "a_stop")
            assert r_stop["t"] == "result" and r_stop["status"] == "stopped"

            await hub.send({"id": "ts_stop", "t": "task.start", "task": {"id": "t_st2", "text": "More", "origin": "ui"}})
            g_stop = await hub.recv_until(lambda f: f.get("re") == "ts_stop")
            assert g_stop["t"] == "task.grant" and g_stop["granted"] is False

            assert browser.start_calls == 0
            assert browser.is_running is False
            assert daemon.public_state()["browser_restarts"] == 0
        finally:
            await daemon.stop_daemon()

        # Also verify manage_browser=False never relaunches an injected browser.
        browser2 = FakeBrowser()
        daemon2 = _make_daemon(
            tmp_path / "unmanaged",
            hub.origin,
            browser=browser2,
            manage_browser=False,
            browser_watchdog_s=0.0,
        )
        try:
            await daemon2.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")
            daemon2.update_settings(accept_ui_tasks=True)
            await hub.send({"id": "ts_u", "t": "task.start", "task": {"id": "t_u", "text": "Work", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts_u")

            browser2.kill()
            await hub.send({"id": "o_u", "t": "observe", "task": "t_u", "shot": False})
            e_u = await hub.recv_until(lambda f: f.get("re") == "o_u")
            assert e_u["t"] == "error"
            assert browser2.start_calls == 0
            assert daemon2.public_state()["browser_restarts"] == 0
        finally:
            await daemon2.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_daemon_grants_exec_download_token_on_approval_and_logs_downloads(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target = {
            "id": 1,
            "tag": "a",
            "role": "link",
            "name": "Get Tool",
            "type": "",
            "href": "https://example.com/tool.exe",
            "form_submit_text": None,
            "is_password": False,
        }
        exec_grants: list[tuple[str | None, float]] = []
        browser.allow_executable_download = lambda tab_id, seconds=30.0: exec_grants.append((tab_id, seconds))  # type: ignore[attr-defined]
        browser.downloads_dir = tmp_path / "data" / "downloads"  # type: ignore[attr-defined]
        dl_records: list[dict[str, Any]] = []
        browser.downloads_since = lambda since_ts, limit=10: [  # type: ignore[attr-defined]
            {"name": r["name"], "bytes": r["bytes"], "total": r["total"], "state": r["state"], "reason": r["reason"]}
            for r in dl_records
            if r["ts"] >= since_ts
        ][-limit:]
        browser.recent_downloads = lambda limit=20: list(dl_records[-limit:])  # type: ignore[attr-defined]

        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            daemon.update_settings(accept_ui_tasks=True)

            # Pre-task download must NOT appear in the new task's observation.
            dl_records.append(
                {
                    "guid": "old",
                    "name": "old.pdf",
                    "url": "https://example.com/old.pdf",
                    "bytes": 100,
                    "total": 100,
                    "state": "done",
                    "reason": "",
                    "ts": time.time() - 60.0,
                    "tab": "T1",
                }
            )

            await hub.send({"id": "ts_dl", "t": "task.start", "task": {"id": "t_dl", "text": "Download tool", "origin": "ui"}})
            g = await hub.recv_until(lambda f: f.get("re") == "ts_dl")
            assert g["granted"] is True

            await hub.send({"id": "o_dl", "t": "observe", "task": "t_dl", "shot": False})
            o_dl = await hub.recv_until(lambda f: f.get("re") == "o_dl")
            assert o_dl["downloads"] == []

            # Clicking executable link triggers approval; approving grants task-scoped executable download token.
            await hub.send({"id": "a_dl", "t": "act", "task": "t_dl", "obs_id": o_dl["obs_id"], "action": {"kind": "click", "id": 1}})
            ask = await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == "a_dl")
            assert ask["approval"]["reason"].startswith("executable download")
            assert daemon.decide_approval(ask["approval"]["id"], "approve") is True
            res = await hub.recv_until(lambda f: f.get("re") == "a_dl")
            assert res["status"] == "done"
            assert exec_grants == [("t_dl", 30.0)]

            # Download event during task is logged to actions.jsonl and appears in obs + public_state.
            rec_now = {
                "guid": "now",
                "name": "tool.exe",
                "url": "https://example.com/tool.exe",
                "bytes": 4096,
                "total": 4096,
                "state": "done",
                "reason": "",
                "ts": time.time(),
                "tab": "T1",
            }
            dl_records.append(rec_now)
            daemon._on_download_event("download.done", rec_now)

            await hub.send({"id": "o_dl2", "t": "observe", "task": "t_dl", "shot": False})
            o_dl2 = await hub.recv_until(lambda f: f.get("re") == "o_dl2")
            assert len(o_dl2["downloads"]) == 1 and o_dl2["downloads"][0]["name"] == "tool.exe"

            pub = daemon.public_state()
            assert pub["downloads_dir"] == str(tmp_path / "data" / "downloads")
            assert any(d["name"] == "tool.exe" for d in pub["downloads"])

            log_lines = [json.loads(line) for line in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            dl_logs = [e for e in log_lines if e.get("event") == "download.done"]
            assert len(dl_logs) == 1
            assert dl_logs[0]["name"] == "tool.exe" and dl_logs[0]["bytes"] == 4096
            assert dl_logs[0]["url"] == "https://example.com/tool.exe"
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_daemon_revokes_exec_download_token_on_stop_task_stop_end_and_relaunch(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        revocations: list[str | None] = []
        browser.revoke_executable_download = lambda task_id=None: revocations.append(task_id)  # type: ignore[attr-defined]
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            daemon.update_settings(accept_ui_tasks=True)

            # 1. Per-task stop revokes synchronously for that task.
            await hub.send({"id": "ts1", "t": "task.start", "task": {"id": "t_one", "text": "One", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts1")
            revocations.clear()
            await daemon.trigger_stop(task_id="t_one", notify_hub=False)
            assert revocations == ["t_one"]

            # 2. task.end revokes synchronously for that task.
            await hub.send({"id": "ts2", "t": "task.start", "task": {"id": "t_two", "text": "Two", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts2")
            revocations.clear()
            daemon._handle_task_end({"t": "task.end", "task": "t_two", "state": "done"})
            assert revocations == ["t_two"]

            # 3. Global STOP latch revokes all tokens synchronously.
            await hub.send({"id": "ts3", "t": "task.start", "task": {"id": "t_three", "text": "Three", "origin": "ui"}})
            await hub.recv_until(lambda f: f.get("re") == "ts3")
            revocations.clear()
            await daemon.trigger_stop(task_id=None, notify_hub=False)
            assert None in revocations

            # 4. Browser relaunch revokes all tokens.
            daemon.resume()
            browser.kill()
            revocations.clear()
            await daemon._ensure_browser()
            assert None in revocations
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_daemon_rate_limits_download_logs_and_logs_suppressed_summary(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.0)
        daemon._dl_log_window_s = 60.0  # the burst must fit in one window even on a loaded machine
        ev_q = daemon.subscribe_events()
        try:
            await daemon.start()
            while not ev_q.empty():
                ev_q.get_nowait()

            for i in range(40):
                daemon._on_download_event(
                    "download.blocked",
                    {"guid": f"g{i}", "name": f"f{i}.exe", "bytes": 0, "reason": "blocked", "url": "https://example.com/a.exe"},
                )

            # Exactly 30 logged to actions.jsonl and 30 log broadcasts.
            lines = [json.loads(l) for l in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            dl_lines = [e for e in lines if e.get("event") == "download.blocked"]
            assert len(dl_lines) == 30

            broadcast_logs = []
            while not ev_q.empty():
                ev = ev_q.get_nowait()
                if ev.get("type") == "log":
                    broadcast_logs.append(ev["data"])
            assert len(broadcast_logs) == 30

            # Roll the window over by moving its start into the past, then emit one more event.
            daemon._dl_log_window_start -= 61.0
            daemon._on_download_event(
                "download.blocked",
                {"guid": "g_after", "name": "after.exe", "bytes": 0, "reason": "blocked", "url": "https://example.com/a.exe"},
            )

            lines2 = [json.loads(l) for l in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            suppressed = [e for e in lines2 if e.get("event") == "download.suppressed"]
            assert len(suppressed) == 1 and suppressed[0]["count"] == 10
            assert sum(1 for e in lines2 if e.get("event") == "download.blocked") == 31
        finally:
            daemon.unsubscribe_events(ev_q)
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_browser_down_and_relaunch_lifecycle_logging(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        lc_state: dict[str, Any] = {
            "pid": 1234,
            "reused": False,
            "exit_code": None,
            "process_alive": True,
            "cdp_connected": True,
        }
        browser.lifecycle_info = lambda: dict(lc_state)  # type: ignore[attr-defined]
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, browser_watchdog_s=0.04)
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            cases = [
                (
                    {"pid": 1234, "reused": False, "exit_code": 0, "process_alive": False, "cdp_connected": False},
                    "Chrome exited normally (its last window was closed or it was told to quit)",
                ),
                (
                    {"pid": 2345, "reused": False, "exit_code": None, "process_alive": True, "cdp_connected": False},
                    "the DevTools connection dropped while Chrome kept running",
                ),
                (
                    {"pid": 3456, "reused": False, "exit_code": 137, "process_alive": False, "cdp_connected": False},
                    "Chrome exited with code 137",
                ),
            ]
            for idx, (down_lc, expected_why) in enumerate(cases, start=1):
                lc_state.clear()
                lc_state.update(down_lc)
                browser.kill()
                await hub.recv_until(lambda f: f.get("t") == "status" and f.get("chrome") == "down", timeout=3.0)

                lines = [json.loads(l) for l in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
                down_evs = [e for e in lines if e.get("event") == "browser.down"]
                assert len(down_evs) == idx
                ev = down_evs[-1]
                assert ev["why"] == expected_why
                assert ev["pid"] == down_lc["pid"]
                assert ev["exit_code"] == down_lc["exit_code"]
                assert ev["process_alive"] == down_lc["process_alive"]
                assert ev["cdp_connected"] == down_lc["cdp_connected"]

                # Relaunch must log "previous" with the pre-close lifecycle_info.
                await daemon._ensure_browser()
                lc_state.update({"pid": down_lc["pid"] + 1, "reused": False, "exit_code": None, "process_alive": True, "cdp_connected": True})
                lines2 = [json.loads(l) for l in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
                relaunch_evs = [e for e in lines2 if e.get("event") == "browser.relaunch"]
                assert len(relaunch_evs) == idx
                assert relaunch_evs[-1]["previous"] == down_lc
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_min_action_gap_enforced_observe_not_delayed_and_settle_ms_logged(tmp_path: Path):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Next page"
        act_times: list[tuple[float, float]] = []

        orig_act = browser.act

        async def _timed_act(action: dict[str, Any]) -> dict[str, Any]:
            t_start = time.monotonic()
            res = await orig_act(action)
            res["settle_ms"] = 123
            t_end = time.monotonic()
            act_times.append((t_start, t_end))
            return res

        browser.act = _timed_act  # type: ignore[method-assign]
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, min_action_gap_s=0.25)
        daemon.config.accept_ui_tasks = True
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            await hub.send({"t": "task.start", "id": "r1", "task": {"id": "t_gap", "text": "test gap", "origin": "ui"}})
            grant = await hub.recv_until(lambda f: f.get("t") == "task.grant" and f.get("re") == "r1")
            assert grant["granted"] is True

            # Action 1
            await hub.send({"t": "observe", "id": "o1", "task": "t_gap", "shot": False})
            obs1 = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == "o1")
            await hub.send({"t": "act", "id": "a1", "task": "t_gap", "obs_id": obs1["obs_id"], "action": {"kind": "click", "id": 1}})
            res1 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a1")
            assert res1["status"] == "done"
            # settle_ms is NOT reported to the model/hub.
            assert "settle_ms" not in res1

            # Observe right after Action 1 must NOT be delayed by min_action_gap_s.
            t_obs0 = time.monotonic()
            await hub.send({"t": "observe", "id": "o2", "task": "t_gap", "shot": False})
            obs2 = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == "o2")
            obs_elapsed = time.monotonic() - t_obs0
            assert obs_elapsed < 0.15, f"observe should not wait for min_action_gap_s, took {obs_elapsed:.3f}s"

            # Action 2 immediately after observe must wait until min_action_gap_s after Action 1 ended.
            await hub.send({"t": "act", "id": "a2", "task": "t_gap", "obs_id": obs2["obs_id"], "action": {"kind": "scroll", "dx": 0, "dy": 100}})
            res2 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a2")
            assert res2["status"] == "done"
            assert len(act_times) == 2
            gap = act_times[1][0] - act_times[0][1]
            assert gap >= 0.24, f"expected gap >= 0.25s, got {gap:.3f}s"

            # settle_ms IS recorded in actions.jsonl.
            lines = [json.loads(l) for l in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            act_logs = [e for e in lines if e.get("event") == "act" and e.get("req_id") in ("a1", "a2")]
            assert len(act_logs) == 2
            assert all(e.get("settle_ms") == 123 for e in act_logs)
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


@pytest.mark.parametrize("per_task_stop", [False, True])
def test_stop_during_gap_wait_cancels_action_without_dispatching(tmp_path: Path, per_task_stop: bool):
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Next page"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, min_action_gap_s=2.0)
        daemon.config.accept_ui_tasks = True
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            await hub.send({"t": "task.start", "id": "r1", "task": {"id": "t_stopgap", "text": "stop during gap", "origin": "ui"}})
            grant = await hub.recv_until(lambda f: f.get("t") == "task.grant" and f.get("re") == "r1")
            assert grant["granted"] is True

            # Action 1 completes immediately.
            await hub.send({"t": "observe", "id": "o1", "task": "t_stopgap", "shot": False})
            obs1 = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == "o1")
            await hub.send({"t": "act", "id": "a1", "task": "t_stopgap", "obs_id": obs1["obs_id"], "action": {"kind": "click", "id": 1}})
            res1 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a1")
            assert res1["status"] == "done"
            assert len(browser.act_calls) == 1

            # Action 2 enters the 2.0s gap wait.
            await hub.send({"t": "observe", "id": "o2", "task": "t_stopgap", "shot": False})
            obs2 = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == "o2")
            t0 = time.monotonic()
            await hub.send({"t": "act", "id": "a2", "task": "t_stopgap", "obs_id": obs2["obs_id"], "action": {"kind": "scroll", "dx": 0, "dy": 100}})
            await asyncio.sleep(0.08)

            # Trigger STOP or stop-task mid-gap.
            await daemon.trigger_stop(task_id="t_stopgap" if per_task_stop else None, notify_hub=False)
            res2 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a2", timeout=1.5)
            elapsed = time.monotonic() - t0
            assert res2["status"] == "stopped", res2
            assert elapsed < 0.8, f"STOP should wake gap wait immediately, took {elapsed:.2f}s"
            assert len(browser.act_calls) == 1, "nothing should be dispatched after STOP during gap wait"
            assert daemon.state.stopped is (not per_task_stop)
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_chain_happy_path_skips_gap_and_runs_policy_approval(tmp_path: Path):
    """Chain k=0..5 succeeds on one obs_id, skips min_action_gap_s for k>=1, and still runs policy/approval."""
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Search"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, min_action_gap_s=1.0)
        daemon.config.accept_ui_tasks = True
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            await hub.send({"t": "task.start", "id": "r1", "task": {"id": "t_chain", "text": "chain test", "origin": "ui"}})
            grant = await hub.recv_until(lambda f: f.get("t") == "task.grant" and f.get("re") == "r1")
            assert grant["granted"] is True

            await hub.send({"t": "observe", "id": "o1", "task": "t_chain", "shot": False})
            obs = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == "o1")
            oid = obs["obs_id"]

            # Run 6 chained actions (k=0..5) on the same obs_id.
            # k=0, 1, 3, 4, 5 are allow; k=2 triggers a local approval ("Submit" button).
            t0 = time.monotonic()
            for k in range(6):
                if k == 2:
                    browser.target["name"] = "Submit"
                    action = {"kind": "click", "id": 1}
                    await hub.send({"t": "act", "id": f"ac_{k}", "task": "t_chain", "obs_id": oid, "chain": k, "action": action})
                    ask = await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == f"ac_{k}")
                    await asyncio.sleep(0.03)
                    assert daemon.decide_approval(ask["approval"]["id"], "approve")
                    res = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == f"ac_{k}")
                    assert res["status"] == "done", res
                    assert res["clocks"]["approval_ms"] >= 15
                    assert res["clocks"]["gap_ms"] == 0
                else:
                    browser.target["name"] = "Search"
                    action = {"kind": "scroll", "dx": 0, "dy": 50 + k}
                    await hub.send({"t": "act", "id": f"ac_{k}", "task": "t_chain", "obs_id": oid, "chain": k, "action": action})
                    res = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == f"ac_{k}")
                    assert res["status"] == "done", res
                    assert res["clocks"]["gap_ms"] == 0
            elapsed = time.monotonic() - t0
            # min_action_gap_s is 1.0s; 5 gaps would take >=5s if not skipped for k>=1.
            assert elapsed < 1.5, f"chain k>=1 must skip min_action_gap_s, took {elapsed:.2f}s"
            assert len(browser.act_calls) == 6
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_chain_refusals_all_cases(tmp_path: Path):
    """Verify every chain refusal case in docs/SKYDIVE.md 3.5 returns failed with 'chain broken: <why>'."""
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Search"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, min_action_gap_s=0.0)
        daemon.config.accept_ui_tasks = True
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            async def _grant(tid: str) -> None:
                await hub.send({"t": "task.start", "id": f"rs_{tid}", "task": {"id": tid, "text": tid, "origin": "ui"}})
                g = await hub.recv_until(lambda f: f.get("t") == "task.grant" and f.get("re") == f"rs_{tid}")
                assert g["granted"] is True

            async def _obs(tid: str, oid_req: str) -> str:
                await hub.send({"t": "observe", "id": oid_req, "task": tid, "shot": False})
                o = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == oid_req)
                return str(o["obs_id"])

            async def _act(req_id: str, tid: str, oid: str, action: dict[str, Any], chain: int = 0, **extra: Any) -> dict[str, Any]:
                frame: dict[str, Any] = {"t": "act", "id": req_id, "task": tid, "obs_id": oid, "chain": chain, "action": action}
                frame.update(extra)
                await hub.send(frame)
                return await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == req_id)

            await _grant("t_ref")

            # 1. Gap in k: starting at k=1 without k=0.
            oid = await _obs("t_ref", "o_gap0")
            n_before = len(browser.act_calls)
            r = await _act("a_start1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 50}, chain=1)
            assert r["status"] == "failed" and r["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 2. Gap in k: k=0 then k=2.
            oid = await _obs("t_ref", "o_gap2")
            assert (await _act("a_k0", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 50}, chain=0))["status"] == "done"
            n_before = len(browser.act_calls)
            r = await _act("a_k2", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 50}, chain=2)
            assert r["status"] == "failed" and r["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 3. k > 5 (k=6 after k=0..5).
            oid = await _obs("t_ref", "o_lim")
            for k in range(6):
                assert (await _act(f"a_lim_{k}", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 10 + k}, chain=k))["status"] == "done"
            n_before = len(browser.act_calls)
            r = await _act("a_lim_6", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 99}, chain=6)
            assert r["status"] == "failed" and r["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 4. Non-done k-1 (blocked by policy).
            oid = await _obs("t_ref", "o_blk")
            r0 = await _act("a_blk0", "t_ref", oid, {"kind": "navigate", "url": "http://127.0.0.1:47900/"}, chain=0)
            assert r0["status"] == "blocked"
            n_before = len(browser.act_calls)
            r1 = await _act("a_blk1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 50}, chain=1)
            assert r1["status"] == "failed" and r1["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 4b. Non-done k-1 (denied by user on local approval).
            oid = await _obs("t_ref", "o_den")
            browser.target["name"] = "Submit"
            await hub.send({"t": "act", "id": "a_den0", "task": "t_ref", "obs_id": oid, "chain": 0, "action": {"kind": "click", "id": 99}})
            ask_den = await hub.recv_until(lambda f: f.get("t") == "approval.ask" and f.get("re") == "a_den0")
            assert daemon.decide_approval(ask_den["approval"]["id"], "deny")
            r0_den = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a_den0")
            assert r0_den["status"] == "denied"
            browser.target["name"] = "Search"
            n_before = len(browser.act_calls)
            r1_den = await _act("a_den1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 55}, chain=1)
            assert r1_den["status"] == "failed" and r1_den["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 5. Non-done k-1 (failed in browser).
            oid = await _obs("t_ref", "o_fail")
            orig_act = browser.act

            async def _fail_once(action: dict[str, Any]) -> dict[str, Any]:
                return {"status": "failed", "detail": "page changed", "changed": {"url": False, "dom": False, "pixels": False, "dialog": False, "new_tab": None}, "error": "page changed"}

            browser.act = _fail_once  # type: ignore[method-assign]
            r0 = await _act("a_fail0", "t_ref", oid, {"kind": "click", "id": 1}, chain=0)
            assert r0["status"] == "failed"
            browser.act = orig_act  # type: ignore[method-assign]
            n_before = len(browser.act_calls)
            r1 = await _act("a_fail1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 50}, chain=1)
            assert r1["status"] == "failed" and r1["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 6. URL change, new_tab, or dialog on k-1 breaks chain.
            for idx, (field, val) in enumerate((("url", True), ("new_tab", "T2"), ("dialog", True))):
                oid = await _obs("t_ref", f"o_chg_{field}")

                async def _chg_act(action: dict[str, Any], _f=field, _v=val) -> dict[str, Any]:
                    res = await orig_act(action)
                    res["changed"][_f] = _v
                    return res

                browser.act = _chg_act  # type: ignore[method-assign]
                r0 = await _act(f"a_chg0_{field}", "t_ref", oid, {"kind": "click", "id": 10 + idx}, chain=0)
                assert r0["status"] == "done"
                browser.act = orig_act  # type: ignore[method-assign]
                n_before = len(browser.act_calls)
                r1 = await _act(f"a_chg1_{field}", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 50}, chain=1)
                assert r1["status"] == "failed" and r1["error"].startswith("chain broken: "), (field, r1)
                assert len(browser.act_calls) == n_before

            # 7. Observe in between k=0 and k=1 breaks chain (both standalone observe and observe inside act).
            oid = await _obs("t_ref", "o_mid0")
            assert (await _act("a_mid0", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 21}, chain=0))["status"] == "done"
            _oid2 = await _obs("t_ref", "o_mid1")
            n_before = len(browser.act_calls)
            r1 = await _act("a_mid1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 21}, chain=1)
            assert r1["status"] == "failed" and r1["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # Observe inside act at k=0 also replaces obs_id so k=1 with old obs_id fails.
            oid = await _obs("t_ref", "o_in0")
            r0 = await _act("a_in0", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 22}, chain=0, observe={"shot": False})
            assert r0["status"] == "done" and "obs" in r0
            n_before = len(browser.act_calls)
            r1 = await _act("a_in1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 22}, chain=1)
            assert r1["status"] == "failed" and r1["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before

            # 8. Agent Chrome relaunch between k=0 and k=1 breaks chain.
            oid = await _obs("t_ref", "o_rel0")
            assert (await _act("a_rel0", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 23}, chain=0))["status"] == "done"
            browser.is_running = False  # triggers _ensure_browser relaunch
            n_before = len(browser.act_calls)
            r1 = await _act("a_rel1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 23}, chain=1)
            assert r1["status"] == "failed" and r1["error"].startswith("chain broken: ")
            assert "relaunch" in r1["error"]
            assert len(browser.act_calls) == n_before

            # 9. STOP between k=0 and k=1: returns stopped while latched, and chain broken after resume.
            oid = await _obs("t_ref", "o_stp0")
            assert (await _act("a_stp0", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 24}, chain=0))["status"] == "done"
            await daemon.trigger_stop(notify_hub=False)
            n_before = len(browser.act_calls)
            r_stp = await _act("a_stp1", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 20}, chain=1)
            assert r_stp["status"] == "stopped"
            assert len(browser.act_calls) == n_before

            daemon.resume()
            r_post = await _act("a_stp2", "t_ref", oid, {"kind": "scroll", "dx": 0, "dy": 20}, chain=1)
            assert r_post["status"] == "failed" and r_post["error"].startswith("chain broken: ")
            assert len(browser.act_calls) == n_before
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())


def test_observe_inside_act_and_clocks_on_result_and_log(tmp_path: Path):
    """Verify observe inside act attaches obs (except stopped / ungranted), registers obs_id,
    never logs obs/b64, and every result + actions.jsonl entry has all 7 clocks."""
    async def run() -> None:
        hub = FakeHub(KEY)
        await hub.start()
        browser = FakeBrowser()
        browser.target["name"] = "Search"
        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, min_action_gap_s=0.12)
        daemon.config.accept_ui_tasks = True
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            await hub.send({"t": "task.start", "id": "r1", "task": {"id": "t_obs", "text": "obs in act", "origin": "ui"}})
            assert (await hub.recv_until(lambda f: f.get("t") == "task.grant" and f.get("re") == "r1"))["granted"] is True

            await hub.send({"t": "observe", "id": "o1", "task": "t_obs", "shot": False})
            obs1 = await hub.recv_until(lambda f: f.get("t") == "obs" and f.get("re") == "o1")

            # 1. done + observe={"shot": True}: attaches obs, becomes latest obs_id usable for next act!
            await hub.send({
                "t": "act", "id": "a1", "task": "t_obs", "obs_id": obs1["obs_id"],
                "action": {"kind": "scroll", "dx": 0, "dy": 50},
                "observe": {"shot": True, "max_elems": 50},
            })
            res1 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a1")
            assert res1["status"] == "done"
            assert "settle_ms" not in res1
            assert "obs" in res1 and isinstance(res1["obs"], dict)
            obs_attached = res1["obs"]
            assert obs_attached["obs_id"] != obs1["obs_id"]
            assert "t" not in obs_attached and "re" not in obs_attached
            assert "shot" in obs_attached
            clocks1 = res1["clocks"]
            assert set(clocks1.keys()) == {"gap_ms", "check_ms", "approval_ms", "run_ms", "settle_ms", "observe_ms", "total_ms"}
            assert all(isinstance(v, int) and v >= 0 for v in clocks1.values())

            # 2. Next act uses the attached obs_id (proving it registered as latest obs!) and waits min_action_gap_s.
            #    Also test blocked + observe: still attaches obs!
            await hub.send({
                "t": "act", "id": "a2", "task": "t_obs", "obs_id": obs_attached["obs_id"],
                "action": {"kind": "navigate", "url": "http://127.0.0.1:47900/"},
                "observe": {"shot": False},
            })
            res2 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a2")
            assert res2["status"] == "blocked"
            assert "obs" in res2 and res2["obs"]["obs_id"] != obs_attached["obs_id"]

            # 3. Chain-broken failed + observe: still attaches obs!
            await hub.send({
                "t": "act", "id": "a3", "task": "t_obs", "obs_id": obs_attached["obs_id"],
                "chain": 1,
                "action": {"kind": "scroll", "dx": 0, "dy": 10},
                "observe": {"shot": False},
            })
            res3 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a3")
            assert res3["status"] == "failed" and res3["error"].startswith("chain broken: ")
            assert "obs" in res3

            # 4. Run a normal done act using res3["obs"]["obs_id"] to verify gap_ms > 0 after a1.
            #    First run one act, then immediately another with obs_id to trigger the 0.12s gap.
            await hub.send({
                "t": "act", "id": "a4", "task": "t_obs", "obs_id": res3["obs"]["obs_id"],
                "action": {"kind": "scroll", "dx": 0, "dy": 20},
                "observe": {"shot": False},
            })
            res4 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a4")
            assert res4["status"] == "done" and "obs" in res4

            await hub.send({
                "t": "act", "id": "a5", "task": "t_obs", "obs_id": res4["obs"]["obs_id"],
                "action": {"kind": "scroll", "dx": 0, "dy": 30},
                "observe": {"shot": False},
            })
            res5 = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a5")
            assert res5["status"] == "done"
            assert res5["clocks"]["gap_ms"] >= 80, res5["clocks"]

            # 5. Ungranted task with observe: MUST NOT attach obs.
            await hub.send({
                "t": "act", "id": "a_ungr", "task": "t_no_grant", "obs_id": res5["obs"]["obs_id"],
                "action": {"kind": "scroll", "dx": 0, "dy": 10},
                "observe": {"shot": False},
            })
            res_ungr = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a_ungr")
            assert res_ungr["status"] == "failed"
            assert "obs" not in res_ungr

            # 6. Stopped with observe: MUST NOT attach obs.
            await daemon.trigger_stop(notify_hub=False)
            await hub.send({
                "t": "act", "id": "a_stop", "task": "t_obs", "obs_id": res5["obs"]["obs_id"],
                "action": {"kind": "scroll", "dx": 0, "dy": 10},
                "observe": {"shot": False},
            })
            res_stop = await hub.recv_until(lambda f: f.get("t") == "result" and f.get("re") == "a_stop")
            assert res_stop["status"] == "stopped"
            assert "obs" not in res_stop
            assert "clocks" in res_stop

            # 7. actions.jsonl contains clocks for every act, and NEVER contains obs/shot/b64.
            raw_log = daemon.config.actions_log_path.read_text(encoding="utf-8")
            assert '"obs"' not in raw_log
            assert '"b64"' not in raw_log
            lines = [json.loads(l) for l in raw_log.splitlines() if l.strip()]
            act_entries = [e for e in lines if e.get("event") == "act"]
            assert len(act_entries) >= 6
            for e in act_entries:
                assert "clocks" in e
                assert set(e["clocks"].keys()) == {"gap_ms", "check_ms", "approval_ms", "run_ms", "settle_ms", "observe_ms", "total_ms"}
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())
