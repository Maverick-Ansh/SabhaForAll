"""Studio actions: Ira starts, checks and stops work in the other parts of Sabha, through a closed list.

  scout     long searches through sabha/scout_jobs.py (start, status, stop keeps what was found)
  watch     page watches (start, status, stop pauses)
  research  the research runner, instant by default; busy is said plainly (409), stop finishes by default
  list      what she can run and what is running now
Unknown kinds are refused; every tool has a walk-through label. No network, no processes.
Run: python tests/test_ira_actions.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sabha.ira_actions import STUDIO_NAMES  # noqa: E402
from sabha.ira_tools import ALL_IRA_TOOLS, TOOL_VERBS, execute_ira_tool, tool_label  # noqa: E402
from sabha.server import Config, Hub  # noqa: E402
from sabha.util import ApiError  # noqa: E402


class FakeRunner:
    def __init__(self):
        self.st = {"running": False, "mission": "", "mode": "", "finishing": False, "how": ""}
        self.started: list[dict] = []
        self.stopped: list[str] = []

    def status(self):
        return dict(self.st)

    def start(self, body):
        if self.st["running"]:
            raise ApiError(409, "a research run is already going: stop it first")
        self.started.append(body)
        self.st.update(running=True, mission="007-agents", mode=body.get("mode"))
        return {**self.st, "title": "Agents that plan"}

    def stop(self, mode="now"):
        self.stopped.append(mode)
        if mode == "finish":
            self.st["finishing"] = True
        else:
            self.st.update(running=False, finishing=False, how="stopped from the app")
        return dict(self.st)


async def scenario() -> None:
    names = {t["function"]["name"] for t in ALL_IRA_TOOLS}
    assert STUDIO_NAMES <= names and all(n in TOOL_VERBS for n in STUDIO_NAMES)
    assert tool_label("studio_start", {"kind": "scout", "query": "quiet fridge"}) == "Starting the work · quiet fridge"
    with tempfile.TemporaryDirectory(prefix="sabha_actions_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        ira = hub.ira
        runner = FakeRunner()
        hub.runner = runner

        async def slow_run(query, *, cancel=None, **kw):
            while not cancel():
                await asyncio.sleep(0.01)
            return {"id": "wr_x", "status": "cancelled", "stop_reason": "cancelled", "waves": [], "stats": {"rounds": 1},
                    "offers": [], "report": "### sealed"}

        async def no_ring(**kw):
            return {}

        try:
            with patch.object(hub.web_research, "run", slow_run), patch.object(ira, "ring_owner", no_ring):
                tool = lambda name, **a: execute_ira_tool(ira, name, a)  # noqa: E731

                out, tr = await tool("studio_list")
                assert tr["ok"] and "scout" in out and "watch" in out and "research" in out
                assert "no run going" in out

                # scout: start, status, stop
                out, tr = await tool("studio_start", kind="scout", query="quiet fridge under 40 dB")
                assert tr["ok"], out
                jid = tr["ref"]["scout_job_id"]
                assert hub.scout_jobs.get(jid)["source"] == "ira" and "do not wait" in out
                await asyncio.sleep(0.03)
                out, tr = await tool("studio_status", kind="scout", id=jid)
                assert tr["ok"] and jid in out and "running" in out
                out, tr = await tool("studio_list")
                assert jid in out
                out, tr = await tool("studio_stop", kind="scout")
                assert not tr["ok"] and "which long search" in out
                out, tr = await tool("studio_stop", kind="scout", id=jid)
                assert tr["ok"]
                for _ in range(100):
                    if hub.scout_jobs.get(jid)["status"] == "cancelled":
                        break
                    await asyncio.sleep(0.01)
                assert hub.scout_jobs.get(jid)["status"] == "cancelled"
                print("PASS  scout: start returns at once, status shows it, stop keeps what was found")

                # watch: start, status, stop pauses
                with patch.object(ira.polls, "_wake", asyncio.Event()):
                    out, tr = await tool("studio_start", kind="watch", url="https://example.com/stock", match="In stock",
                                         notify_on="appear", every_s=300)
                assert tr["ok"], out
                pid = tr["ref"]["page_watch_id"]
                assert ira.polls.get(pid)["notify_on"] == "appear" and "In stock" in out
                out, tr = await tool("studio_status", kind="watch")
                assert pid in out and "(active" in out
                out, tr = await tool("studio_stop", kind="watch", id=pid)
                assert tr["ok"] and ira.polls.get(pid)["status"] == "paused"
                out, tr = await tool("studio_start", kind="watch", url="file:///etc/passwd")
                assert not tr["ok"], "the page watch rules hold for Ira too"
                print("PASS  watch: start, status, stop pauses it; the watch rules still apply")

                # research: instant by default, busy said plainly, stop finishes by default
                out, tr = await tool("studio_start", kind="research", topic="How do agents plan over long horizons?")
                assert tr["ok"] and runner.started[-1] == {"topic": "How do agents plan over long horizons?", "mode": "instant"}
                assert tr["ref"] == {"tab": "research", "mission": "007-agents"}
                out, tr = await tool("studio_start", kind="research", topic="Something else entirely, please")
                assert not tr["ok"] and "cannot start" in out and "007-agents" in out and len(runner.started) == 1
                out, tr = await tool("studio_status", kind="research")
                assert "running" in out
                out, tr = await tool("studio_stop", kind="research")
                assert runner.stopped == ["finish"] and "finishing" in out
                out, tr = await tool("studio_stop", kind="research", mode="now")
                assert runner.stopped[-1] == "now" and "stopped" in out
                print("PASS  research: instant by default, busy is said plainly, stop finishes first by default")

                out, tr = await tool("studio_start", kind="shell", query="rm -rf /")
                assert not tr["ok"] and "kind is one of" in out
                out, tr = await tool("studio_status", kind="scout", id="sj_missing")
                assert not tr["ok"]
                print("PASS  only the listed kinds can be run")
        finally:
            await hub.close()


def test_ira_actions() -> None:
    asyncio.run(scenario())


if __name__ == "__main__":
    test_ira_actions()
    print("ALL STUDIO ACTION TESTS PASSED")
