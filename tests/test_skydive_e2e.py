"""End to end on one machine: the hub's Skydive (api.py + brain.py) and the laptop's HandsDaemon (link.py, daemon.py,
policy.py, browser.py) talking over a real WebSocket, with a real headless Chrome (--disable-gpu) on a local page.

Only the model is scripted: `PageModel` reads the element list in each observation the way Holo would and answers
with one tool call. Everything else is the code that ships.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from sabha.skydive import brain as B
from sabha.skydive import protocol
from sabha.skydive.api import Skydive, add_routes
from sabha.skydive.hands.chrome import find_chrome
from sabha.skydive.hands.config import HandsConfig
from sabha.skydive.hands.daemon import HandsDaemon

PAGES = Path(__file__).resolve().parent / "skydive_pages"
KEY_HEX = protocol.new_key()
KEY = protocol.parse_key(KEY_HEX)
pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Google Chrome not installed")


def element_id(text: str, label: str) -> int:
    m = re.search(r"^\[(\d+)\][^\n]*\"" + re.escape(label), text, re.M)
    assert m, f"no element labelled {label!r} in:\n{text}"
    return int(m.group(1))


class PageModel:
    """A scripted model. Each step is a function from the latest observation text to (tool name, arguments)."""

    base_url, model, think = "fake", "fake", "off"

    def __init__(self, steps):
        self.steps = list(steps)
        self.seen: list[str] = []

    async def chat(self, messages, tools):
        await asyncio.sleep(0.01)
        last = next(m for m in reversed(messages) if m["role"] == "user" and isinstance(m.get("content"), list))
        text = "\n".join(p.get("text", "") for p in last["content"] if p.get("type") == "text")
        assert any(p.get("type") == "image_url" for p in last["content"]), "the observation carries no screenshot"
        self.seen.append(text)
        name, args = self.steps.pop(0)(text) if self.steps else ("answer", {"content": "out of script"})
        call = {"id": f"c{len(self.seen)}", "name": name, "arguments": json.dumps(args)}
        return B.Reply(content="", reasoning="", tool_calls=[call], usage={}, seconds=0.01)


class Rig:
    """Page server + hub app + laptop daemon (with its own headless Chrome) in one event loop."""

    def __init__(self, tmp: Path, model: PageModel, *, accept_ui_tasks: bool = True):
        self.tmp, self.model, self.accept_ui_tasks = tmp, model, accept_ui_tasks
        self.events: list[tuple[str, dict]] = []
        self.runners: list[web.AppRunner] = []

    async def _serve(self, app: web.Application) -> str:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.runners.append(runner)
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def __aenter__(self) -> "Rig":
        pages = web.Application()
        pages.router.add_static("/", PAGES)
        self.page_base = await self._serve(pages)

        self.sk = Skydive(emit=lambda t, d: self.events.append((t, d)), key=KEY, model=self.model)
        hub = SimpleNamespace(skydive=self.sk)

        async def body_of(request):
            return await request.json()

        app = web.Application()
        add_routes(app.router, lambda _r: hub, body_of)
        self.hub_base = await self._serve(app)

        cfg = HandsConfig.load(config_dir=self.tmp / "cfg", data_dir=self.tmp / "data", create=True)
        cfg.set_key_hex(KEY_HEX)
        cfg.hub_url_override = self.hub_base
        cfg.accept_ui_tasks = self.accept_ui_tasks
        cfg.settle_quiet_s = 0.05
        cfg.settle_cap_s = 0.5
        cfg.min_action_gap_s = 0.0
        cfg.save()
        self.daemon = HandsDaemon(cfg, allow_origins={self.page_base}, allow_http_loopback=True, use_watcher=False,
                                  backoff_base_s=0.05, backoff_max_s=0.3)
        await self.daemon.start()
        await self.until(lambda: self.sk.link.current is not None and self.sk.link.current.status, 20,
                         "the laptop never connected to the hub")
        self.http = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.http.close()
        await self.daemon.stop_daemon()
        await self.sk.close()
        for r in self.runners:
            await r.cleanup()

    async def until(self, cond, timeout: float, what: str):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            v = cond()
            if v:
                return v
            await asyncio.sleep(0.05)
        raise AssertionError(what)

    async def post(self, path: str, body: dict | None = None) -> dict:
        async with self.http.post(self.hub_base + path, json=body or {}) as r:
            assert r.status == 200, await r.text()
            return await r.json()

    async def get(self, path: str) -> dict:
        async with self.http.get(self.hub_base + path) as r:
            assert r.status == 200, await r.text()
            return await r.json()

    async def finished(self, task_id: str, timeout: float = 60) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            t = await self.get(f"/api/skydive/tasks/{task_id}")
            if t["state"] in ("done", "failed", "stopped"):
                return t
            await asyncio.sleep(0.1)
        raise AssertionError(f"task {task_id} did not finish: {t}")


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 120))


def test_ui_task_drives_the_agent_chrome(tmp_path):
    """A task typed in the Sabha UI: navigate, click, type, answer. Every hop is real except the model."""

    async def main():
        model = PageModel([
            lambda t: ("navigate", {"url": rig.page_base + "/e2e.html"}),
            lambda t: ("click", {"element": "Count up", "id": element_id(t, "Count up (0)")}),
            lambda t: ("type", {"element": "Order note", "id": element_id(t, "Order note"), "text": "héllo wörld"}),
            lambda t: ("answer", {"content": "count=" + ("1" if '"Count up (1)"' in t else "?")
                                  + " note=" + ("ok" if "héllo wörld" in t else "missing")}),
        ])
        async with Rig(tmp_path, model) as rig:
            state = await rig.get("/api/skydive/state")
            assert state["link"]["connected"] and state["link"]["status"]["chrome"] == "up"
            task = await rig.post("/api/skydive/tasks", {"text": "count up once and write a note"})
            done = await rig.finished(task["id"])
            assert done["state"] == "done", done
            assert done["answer"] == "count=1 note=ok"
            actions = [e for e in done["log"] if e["kind"] == "skydive.action"]
            assert [a["result"]["status"] for a in actions] == ["done", "done", "done"]
            assert actions[0]["result"]["changed"]["url"]
            steps = [e for e in done["log"] if e["kind"] == "skydive.step"]
            assert len(steps) == 4 and all(s["shot_id"] for s in steps)
            async with rig.http.get(f"{rig.hub_base}/api/skydive/shots/{steps[-1]['shot_id']}.jpg") as r:
                assert r.status == 200 and (await r.read())[:2] == b"\xff\xd8"
            # The laptop saw the whole task and dropped the grant when it ended.
            await rig.until(lambda: done["id"] not in rig.daemon._grants, 5, "grant kept after task.end")

    run(main())


def test_console_task_and_local_approval(tmp_path):
    """A task typed in the laptop console is granted by its client id; a risky click waits for the laptop."""

    async def main():
        model = PageModel([
            lambda t: ("navigate", {"url": rig.page_base + "/e2e.html"}),
            lambda t: ("type", {"element": "Order note", "id": element_id(t, "Order note"), "text": "two apples"}),
            lambda t: ("click", {"element": "Place order", "id": element_id(t, "Place order")}),
            lambda t: ("answer", {"content": "placed" if "Order placed: two apples" in t else "not placed"}),
        ])
        async with Rig(tmp_path, model, accept_ui_tasks=False) as rig:
            sent = rig.daemon.submit_user_task("order two apples")
            task_id = await rig.until(lambda: next((t.id for t in rig.sk.manager.tasks.values()
                                                    if t.client_id == sent["client_id"]), None), 10,
                                      "the console task never reached the hub")
            assert rig.sk.manager.tasks[task_id].source == "console"
            ap = await rig.until(lambda: next(iter(rig.daemon._pending_approvals.values()), None), 40,
                                 "the risky click never asked for approval")
            # The hub shows it read-only and gave the waiting act more time.
            await rig.until(lambda: ap.id in rig.sk.link.approvals, 5, "the hub never heard of the approval")
            shown = (await rig.get("/api/skydive/state"))["approvals"]
            assert [(a["id"], a["status"]) for a in shown] == [(ap.id, "pending")]  # what the Sabha UI reads
            pend = next(p for p in rig.sk.link.current._pending.values() if p.kind == "act")
            assert pend.asked and pend.deadline - time.monotonic() > B.ACT_TIMEOUT_S + 200
            await asyncio.sleep(B.ACT_TIMEOUT_S / 30)
            assert rig.daemon.decide_approval(ap.id, "approve")
            done = await rig.finished(task_id)
            assert done["state"] == "done" and done["answer"] == "placed", done
            await rig.until(lambda: ap.id not in rig.sk.link.approvals, 5, "the approval stayed pending on the hub")
            last = [d for t, d in rig.events if t == "skydive.approval"][-1]
            assert last["id"] == ap.id and last["status"] == "done" and last["decision"] == "approve"

    run(main())


def test_denied_approval_is_reported_to_the_model(tmp_path):
    async def main():
        model = PageModel([
            lambda t: ("navigate", {"url": rig.page_base + "/e2e.html"}),
            lambda t: ("click", {"element": "Place order", "id": element_id(t, "Place order")}),
            lambda t: ("answer", {"content": "gave up"}),
        ])
        async with Rig(tmp_path, model) as rig:
            task = await rig.post("/api/skydive/tasks", {"text": "place the order"})
            ap = await rig.until(lambda: next(iter(rig.daemon._pending_approvals.values()), None), 40,
                                 "the risky click never asked for approval")
            assert rig.daemon.decide_approval(ap.id, "deny")
            done = await rig.finished(task["id"])
            assert done["state"] == "done", done
            act = [e for e in done["log"] if e["kind"] == "skydive.action"][-1]
            assert act["result"]["status"] == "denied"

    run(main())


def test_stop_in_sabha_ui_latches_the_laptop(tmp_path):
    async def main():
        model = PageModel([
            lambda t: ("navigate", {"url": rig.page_base + "/e2e.html"}),
            lambda t: ("click", {"element": "Place order", "id": element_id(t, "Place order")}),
        ])
        async with Rig(tmp_path, model) as rig:
            task = await rig.post("/api/skydive/tasks", {"text": "place the order"})
            await rig.until(lambda: rig.daemon._pending_approvals, 40, "no approval to interrupt")
            await rig.post("/api/skydive/stop")
            done = await rig.finished(task["id"])
            assert done["state"] == "stopped", done
            await rig.until(lambda: rig.daemon.state.stopped, 5, "the laptop did not latch STOP")
            assert not rig.daemon._pending_approvals
            # Latched: a new task is refused by the laptop until Resume there.
            again = await rig.post("/api/skydive/tasks", {"text": "anything"})
            refused = await rig.finished(again["id"])
            assert refused["state"] == "failed" and "STOP" in refused["error"], refused
            rig.daemon.resume()
            assert not rig.daemon.state.stopped

    run(main())


def test_stopping_one_task_does_not_latch(tmp_path):
    async def main():
        model = PageModel([
            lambda t: ("navigate", {"url": rig.page_base + "/e2e.html"}),
            lambda t: ("click", {"element": "Place order", "id": element_id(t, "Place order")}),
        ])
        async with Rig(tmp_path, model) as rig:
            task = await rig.post("/api/skydive/tasks", {"text": "place the order"})
            await rig.until(lambda: rig.daemon._pending_approvals, 40, "no approval to interrupt")
            await rig.post(f"/api/skydive/tasks/{task['id']}/stop")
            done = await rig.finished(task["id"])
            assert done["state"] == "stopped", done
            await rig.until(lambda: not rig.daemon._pending_approvals, 5, "the approval outlived its task")
            assert not rig.daemon.state.stopped
            assert task["id"] not in rig.daemon._grants

    run(main())
