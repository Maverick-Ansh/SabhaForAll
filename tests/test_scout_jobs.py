"""Extended Scout: the wave loop's stopping rules, and detached jobs with their routes. No network.

The wave loop runs against fake search, page reading and model calls:
  saturated      two waves in a row that find no new page and no new site stop the search
  budget_pages   the 30-page budget stops it
  sufficient     the critic is satisfied
  no_followups   the critic only suggests searches already run (they are never run twice)
  cancelled      Stop seals what was found with no more model time
  budget_time    the time budget stops it after the first wave
Jobs: 202 receipt, progress, list/get, cancel, the owner is told, 429 past two at once, a job running when
the hub stopped is marked interrupted on the next start, /jobs is never read as a run id.
Run: python tests/test_scout_jobs.py
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sabha import webtools  # noqa: E402
from sabha.server import Config, Hub, create_app  # noqa: E402
from sabha.web_research import EXTENDED  # noqa: E402


class FakeWeb:
    """multi_search returns `per_wave` results; new ones while `fresh` says so, else the same old ones."""

    def __init__(self, fresh=lambda wave: True, per_wave: int = 4):
        self.fresh, self.per_wave, self.wave, self.searched = fresh, per_wave, 0, []
        self.n = itertools.count()

    def search(self, queries, **kw):
        self.wave += 1
        self.searched.extend(queries)
        if self.fresh(self.wave):
            ids = [next(self.n) for _ in range(self.per_wave)]
        else:
            ids = list(range(self.per_wave))
        res = [{"url": f"https://site{i}.example/p{i}", "domain": f"site{i}.example", "title": f"Page {i}",
                "snippet": f"fact {i}", "score": 1.0, "engines": ["fake"]} for i in ids]
        return {"results": res, "offers": [], "engines": ["fake"]}

    @staticmethod
    def fetch(urls, **kw):
        return [{"url": u, "ok": True, "title": u, "text": "body " + u} for u in urls[: kw.get("max_pages", 4)]]


def critic(*, sufficient_at: int | None = None, repeat: bool = False):
    calls = itertools.count(1)

    async def llm_json(system, user, **kw):
        if "QUERIES ALREADY RUN" not in user:  # the planner
            return {"mode": "general", "queries": ["alpha", "beta", "gamma"]}
        n = next(calls)
        if sufficient_at and n >= sufficient_at:
            return {"sufficient": True}
        if repeat:
            return {"sufficient": False, "gap_reason": "more", "follow_up_queries": ["Alpha!", "beta"]}
        return {"sufficient": False, "gap_reason": f"gap {n}", "follow_up_queries": [f"q{n}a", f"q{n}b", f"q{n}c", f"q{n}d"]}

    return llm_json


async def wave_rules() -> None:
    with tempfile.TemporaryDirectory(prefix="sabha_scout_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        m = hub.web_research
        wrote = []

        async def llm_text(system, user, **kw):
            wrote.append(kw.get("max_tokens"))
            return "REPORT"

        async def run(web_, llm_json, **kw):
            with patch.object(webtools, "multi_search", web_.search), \
                 patch.object(webtools, "fetch_pages_parallel", web_.fetch), \
                 patch.object(m, "_llm_json", llm_json), patch.object(m, "_llm_text", llm_text):
                return await m.run("best ergonomic chair", depth="extended", **kw)

        try:
            w = FakeWeb(fresh=lambda k: k == 1)
            rec = await run(w, critic())
            assert rec["stop_reason"] == "saturated" and len(rec["waves"]) == 3, (rec["stop_reason"], rec["waves"])
            assert rec["status"] == "complete" and rec["report"] == "REPORT" and wrote[-1] == 2200
            assert [x["new_pages"] for x in rec["waves"]] == [4, 0, 0]
            assert rec["waves"][0]["gap"] == "gap 1" and len(rec["waves"][1]["queries"]) == EXTENDED["queries_per_wave"]
            print("PASS  two stale waves in a row: saturated")

            w = FakeWeb(per_wave=12)
            rec = await run(w, critic(), max_rounds=8)
            assert rec["stop_reason"] == "budget_pages", rec["stop_reason"]
            assert rec["stats"]["pages_read"] == EXTENDED["max_pages"], rec["stats"]
            assert len(rec["sources"]) == EXTENDED["sources"]
            print("PASS  the page budget stops it at 30 pages")

            rec = await run(FakeWeb(), critic(sufficient_at=2))
            assert rec["stop_reason"] == "sufficient" and len(rec["waves"]) == 2
            print("PASS  stops when the critic has enough")

            w = FakeWeb()
            rec = await run(w, critic(repeat=True))
            assert rec["stop_reason"] == "no_followups" and w.searched == ["alpha", "beta", "gamma"], w.searched
            print("PASS  a search already run is never run again")

            w = FakeWeb()
            waves_seen = []

            def cancel():
                return w.wave >= 2

            n_before = len(wrote)
            rec = await run(w, critic(), cancel=cancel, progress_cb=lambda msg, d: waves_seen.append(d.get("phase")))
            assert rec["stop_reason"] == "cancelled" and rec["status"] == "cancelled" and len(rec["waves"]) == 2
            assert len(wrote) == n_before, "no model time after Stop"
            assert rec["report"].startswith("### Live Web Research") and rec["sources"]
            assert "search" in waves_seen and "write" in waves_seen
            print("PASS  Stop seals what was found, with no more model time")

            w = FakeWeb()
            t_real = time.time
            start = t_real()
            with patch("sabha.web_research.time.time", lambda: t_real() + (100.0 if w.wave >= 1 else 0.0)):
                rec = await run(w, critic(), time_budget_s=50)
            del start
            assert rec["stop_reason"] == "budget_time" and len(rec["waves"]) == 1, rec["stop_reason"]
            print("PASS  the time budget stops it after the first wave")
            assert m.get(rec["id"])["stop_reason"] == "budget_time", "saved with its stop reason"
        finally:
            await hub.close()


async def jobs() -> None:
    with tempfile.TemporaryDirectory(prefix="sabha_jobs_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        gate = asyncio.Event()
        rang = []

        async def fake_run(query, *, cancel=None, progress_cb=None, **kw):
            assert kw["depth"] == "extended"
            for wave in range(1, 100):
                progress_cb(f"Round {wave}: searching", {"phase": "search", "round": wave, "queries": [f"{query} {wave}"]})
                await asyncio.sleep(0.01)
                if cancel():
                    return {"id": "wr_c", "status": "cancelled", "stop_reason": "cancelled", "waves": [{"wave": wave}],
                            "stats": {"rounds": wave, "pages_read": 3, "urls_scanned": 9}, "offers": [], "report": "### x\nSealed."}
                if gate.is_set():
                    return {"id": "wr_d", "status": "complete", "stop_reason": "saturated", "waves": [{"wave": 1}, {"wave": 2}],
                            "stats": {"rounds": 2, "pages_read": 11, "urls_scanned": 30},
                            "offers": [{"price_raw": "INR 9,999", "merchant": "shop.example"}], "report": "### r"}

        async def fake_ring(**kw):
            rang.append(kw)
            return {}

        try:
            with patch.object(hub.web_research, "run", fake_run), patch.object(hub.ira, "ring_owner", fake_ring):
                async with TestClient(TestServer(create_app(hub))) as cli:
                    r = await cli.post("/api/web-research/jobs", json={"query": "  quiet mechanical keyboard  "})
                    assert r.status == 202, await r.text()
                    a = await r.json()
                    assert a["status"] == "running" and a["query"] == "quiet mechanical keyboard" and a["depth"] == "extended"
                    r = await cli.post("/api/web-research/jobs", json={"query": "standing desk"})
                    b = await r.json()
                    r = await cli.post("/api/web-research/jobs", json={"query": "third"})
                    assert r.status == 429, "at most two at once"
                    r = await cli.post("/api/web-research/jobs", json={"query": "  "})
                    assert r.status == 400
                    await asyncio.sleep(0.05)
                    r = await cli.get(f"/api/web-research/jobs/{a['id']}")
                    live = await r.json()
                    assert live["steps"] and live["waves"] and live["waves"][0]["queries"] == ["quiet mechanical keyboard 1"]
                    print("PASS  a job starts with a 202 receipt and shows its waves as it goes; two at once at most")

                    r = await cli.post(f"/api/web-research/jobs/{b['id']}/cancel")
                    assert (await r.json())["status"] in ("cancelling", "cancelled")
                    for _ in range(100):
                        if hub.scout_jobs.jobs[b["id"]]["status"] == "cancelled":
                            break
                        await asyncio.sleep(0.01)
                    jb = hub.scout_jobs.get(b["id"])
                    assert jb["status"] == "cancelled" and jb["run_id"] == "wr_c" and jb["ended_ts"], jb
                    print("PASS  Stop ends a job and keeps what it found")

                    gate.set()
                    for _ in range(100):
                        if hub.scout_jobs.jobs[a["id"]]["status"] == "done":
                            break
                        await asyncio.sleep(0.01)
                    ja = hub.scout_jobs.get(a["id"])
                    assert ja["status"] == "done" and ja["stop_reason"] == "saturated" and ja["run_id"] == "wr_d"
                    assert ja["summary"].startswith("Lowest verified: INR 9,999")
                    said = [m for m in hub.ira.chat if m.get("kind") == "scout_job"]
                    assert len(said) == 2 and "stopped once new waves found nothing new" in said[-1]["text"], said
                    assert said[-1]["ref"]["web_scout_id"] == "wr_d"
                    assert len(rang) == 2 and rang[-1]["urgent"] is False
                    print("PASS  the owner is told in chat and on their phone when a job ends")

                    r = await cli.get("/api/web-research/jobs")
                    ids = [j["id"] for j in (await r.json())["jobs"]]
                    assert set(ids) == {a["id"], b["id"]}
                    r = await cli.get("/api/web-research/jobs/sj_nope")
                    assert r.status == 404
                    r = await cli.get("/api/web-research")
                    assert r.status == 200, "the run list still answers next to /jobs"
                    print("PASS  list, get, 404, and /jobs is not read as a run id")

                    # a job running when the hub stops is marked interrupted on the next start
                    gate.clear()
                    r = await cli.post("/api/web-research/jobs", json={"query": "left running"})
                    c = await r.json()
                    await asyncio.sleep(0.03)
                    path = hub.scout_jobs.dir / f"{c['id']}.json"
                    assert json.loads(path.read_text("utf-8"))["status"] == "running"
        finally:
            await hub.close()
        on_disk = json.loads((Path(td) / "hub" / "web_research" / "jobs" / f"{c['id']}.json").read_text("utf-8"))
        assert on_disk["status"] == "interrupted", on_disk["status"]
        hub2 = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        try:
            assert hub2.scout_jobs.get(c["id"])["status"] == "interrupted"
            assert hub2.scout_jobs.get(a["id"])["status"] == "done"
        finally:
            await hub2.close()
        print("PASS  closing the hub stops running jobs; they read as interrupted after a restart")


async def tool() -> None:
    """Ira's web_scout tool starts a job for depth=extended and answers with a receipt at once."""
    from sabha.ira_tools import execute_ira_tool

    with tempfile.TemporaryDirectory(prefix="sabha_tool_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))

        async def slow_run(query, **kw):
            await asyncio.sleep(30)

        try:
            with patch.object(hub.web_research, "run", slow_run):
                t0 = time.perf_counter()
                out, trace = await execute_ira_tool(hub.ira, "web_scout", {"query": "rain jacket", "depth": "extended"})
                assert time.perf_counter() - t0 < 1, "a receipt, not a wait"
                jid = trace["ref"]["scout_job_id"]
                assert hub.scout_jobs.get(jid)["status"] == "running" and hub.scout_jobs.get(jid)["source"] == "ira"
                assert "long search" in out.lower() and jid in out
        finally:
            await hub.close()
    print("PASS  web_scout depth=extended starts a job and returns a receipt")


def test_scout_jobs() -> None:
    asyncio.run(wave_rules())
    asyncio.run(jobs())
    asyncio.run(tool())


if __name__ == "__main__":
    test_scout_jobs()
    print("ALL SCOUT JOB TESTS PASSED")
