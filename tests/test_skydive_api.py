"""The hub side of Skydive inside the real Sabha app (server.create_app): auth, the link socket, request bookkeeping."""

from __future__ import annotations

import asyncio
import json
import time

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from sabha.skydive import protocol
from sabha.skydive.api import APPROVAL_EXTRA_S, LINK_PATH, HandsLink
from sabha.skydive.brain import ACT_TIMEOUT_S, HandsGone

KEY_HEX = protocol.new_key()
KEY = protocol.parse_key(KEY_HEX)
TOKEN = "t0ken-for-tests"


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


async def sabha_client(tmp_path, monkeypatch, key_hex: str | None = KEY_HEX) -> TestClient:
    from sabha.server import Config, Hub, create_app

    if key_hex is None:
        monkeypatch.delenv("SKYDIVE_KEY", raising=False)
    else:
        monkeypatch.setenv("SKYDIVE_KEY", key_hex)
    hub = Hub(Config(data_dir=tmp_path / "hub", token=TOKEN, demo=True))
    client = TestClient(TestServer(create_app(hub)))
    await client.start_server()
    return client


async def handshake(client: TestClient, key: bytes = KEY, headers: dict | None = None):
    ws = await client.ws_connect(LINK_PATH, headers=headers or {})
    hello, nh = protocol.hands_hello("test-laptop", {"desktop": False})
    await ws.send_str(json.dumps(hello))
    challenge = json.loads((await ws.receive(timeout=5)).data)
    auth, channel = protocol.hands_answer(key, nh, challenge)
    await ws.send_str(json.dumps(auth))
    return ws, channel


def test_routes_need_the_sabha_token_but_the_link_does_not(tmp_path, monkeypatch):
    async def main():
        client = await sabha_client(tmp_path, monkeypatch)
        try:
            for method, path in (("GET", "/api/skydive/state"), ("POST", "/api/skydive/tasks"),
                                 ("POST", "/api/skydive/stop"), ("GET", "/api/skydive/tasks/x"),
                                 ("GET", "/api/skydive/shots/x.jpg"), ("POST", "/api/skydive/tasks/x/message")):
                r = await client.request(method, path)
                assert r.status == 401, (method, path, r.status)
            auth = {"Authorization": f"Bearer {TOKEN}"}
            r = await client.get("/api/skydive/state", headers=auth)
            body = await r.json()
            assert r.status == 200 and body["link"]["paired"] and not body["link"]["connected"]
            # Only an exact GET of the link path skips the token.
            assert (await client.post(LINK_PATH)).status == 401
            assert (await client.get(LINK_PATH + "/x")).status == 401
            # A browser (it always sends Origin) cannot open the link, token or not.
            r = await client.get(LINK_PATH, headers={"Origin": "https://evil.example"})
            assert r.status == 403
        finally:
            await client.close()

    run(main())


def test_link_handshake_and_ready(tmp_path, monkeypatch):
    async def main():
        client = await sabha_client(tmp_path, monkeypatch)
        hub = client.server.app[__import__("sabha.server", fromlist=["HUB_KEY"]).HUB_KEY]
        try:
            ws, channel = await handshake(client)
            ready = channel.open((await ws.receive(timeout=5)).data)
            assert ready["t"] == "ready" and ready["session"] and ready["boot"] == hub.skydive.boot_id
            await ws.send_str(channel.seal({"t": "status", "stopped": False, "chrome": "up", "tabs": 1, "caps": {}}))
            for _ in range(50):
                if hub.skydive.link.current and hub.skydive.link.current.status:
                    break
                await asyncio.sleep(0.02)
            r = await client.get("/api/skydive/state", headers={"X-Sabha-Token": TOKEN})
            link = (await r.json())["link"]
            assert link["connected"] and link["device"] == "test-laptop" and link["status"]["chrome"] == "up"
            # A second session with the key replaces the first (the same laptop reconnecting).
            ws2, channel2 = await handshake(client)
            assert channel2.open((await ws2.receive(timeout=5)).data)["t"] == "ready"
            closed = await ws.receive(timeout=5)
            assert closed.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED) and ws.close_code == 4002
            # A tampered frame ends the session.
            sealed = json.loads(channel2.seal({"t": "status", "stopped": True}))
            sealed["stopped"] = False
            await ws2.send_str(json.dumps(sealed))
            await ws2.receive(timeout=5)
            assert ws2.close_code == 4001
            await ws2.close()
        finally:
            await client.close()

    run(main())


def test_wrong_key_gets_no_session(tmp_path, monkeypatch):
    async def main():
        client = await sabha_client(tmp_path, monkeypatch)
        try:
            with pytest.raises(protocol.AuthError):  # the hub's proof does not verify with the wrong key
                await handshake(client, key=protocol.parse_key(protocol.new_key()))
        finally:
            await client.close()

    run(main())


def test_hands_with_a_bad_proof_are_refused(tmp_path, monkeypatch):
    async def main():
        client = await sabha_client(tmp_path, monkeypatch)
        try:
            ws = await client.ws_connect(LINK_PATH)
            hello, nh = protocol.hands_hello("intruder", {})
            await ws.send_str(json.dumps(hello))
            challenge = json.loads((await ws.receive(timeout=5)).data)
            auth, _ = protocol.hands_answer(KEY, nh, challenge)
            auth["proof"] = "0" * len(auth.get("proof", "0" * 64))
            await ws.send_str(json.dumps(auth))
            msg = await ws.receive(timeout=5)
            assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED) and ws.close_code == 4001
        finally:
            await client.close()

    run(main())


def test_unpaired_box_refuses_the_link(tmp_path, monkeypatch):
    async def main():
        client = await sabha_client(tmp_path, monkeypatch, key_hex=None)
        try:
            assert (await client.get(LINK_PATH)).status == 503
            r = await client.get("/api/skydive/state", headers={"X-Sabha-Token": TOKEN})
            assert (await r.json())["link"]["paired"] is False
        finally:
            await client.close()

    run(main())


class _FakeWS:
    def __init__(self):
        self.sent: list[str] = []

    async def send_str(self, s: str) -> None:
        self.sent.append(s)


def _link() -> HandsLink:
    skey = b"k" * 32
    return HandsLink(ws=_FakeWS(), channel=protocol.Channel(skey, "hub"), device="d", session="s")


def test_requests_late_replies_and_approval_deadlines():
    async def main():
        link = _link()
        # A reply nobody waits for is ignored, never acted on.
        assert not link.deliver({"t": "result", "re": "r99", "status": "done"})

        act = asyncio.create_task(link.act("t1", "o_1", {"kind": "click", "x": 1, "y": 1}, timeout=0.3))
        await asyncio.sleep(0.05)
        (rid, pend), = link._pending.items()
        assert pend.kind == "act" and not pend.asked
        link.approval_asked(rid)  # the laptop is asking its person: the act gets their time
        assert pend.asked and pend.deadline - time.monotonic() > APPROVAL_EXTRA_S
        link.expire(time.monotonic() + 1.0)
        assert not act.done()
        assert link.deliver({"t": "result", "re": rid, "status": "denied", "detail": "", "changed": {}})
        assert (await act)["status"] == "denied"
        assert not link.deliver({"t": "result", "re": rid, "status": "done"})  # a duplicate is late

        obs = asyncio.create_task(link.observe("t1", timeout=0.1))
        await asyncio.sleep(0.05)
        (rid2, pend2), = link._pending.items()
        link.approval_asked(rid2)  # only acts wait for approvals
        assert not pend2.asked
        link.expire(time.monotonic() + 1.0)
        with pytest.raises(asyncio.TimeoutError):
            await obs

        err = asyncio.create_task(link.observe("t1", timeout=5))
        await asyncio.sleep(0.01)
        (rid3, _), = link._pending.items()
        link.deliver({"t": "error", "re": rid3, "error": "stopped", "status": "stopped"})
        assert (await err)["status"] == "stopped"

        pending = asyncio.create_task(link.act("t1", "o_2", {"kind": "back"}, timeout=5))
        await asyncio.sleep(0.01)
        link.drop("gone")
        with pytest.raises(HandsGone):
            await pending
        with pytest.raises(HandsGone):
            await link.send({"t": "ping"})
        assert ACT_TIMEOUT_S < APPROVAL_EXTRA_S

    run(main())
