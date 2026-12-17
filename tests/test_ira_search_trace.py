"""A long web search is visible while it runs: angles searched, sites read, the gap chased, round 2.

Offline: the search engines, page fetches and the research model are stubbed.
Run: python tests/test_ira_search_trace.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sabha import webtools  # noqa: E402
from sabha.ira_tools import _sub_steps  # noqa: E402
from sabha.ira_turns import Turn  # noqa: E402
from sabha.server import Config, Hub  # noqa: E402


def fake_multi_search(queries, **kw):
    res = [{"url": f"https://site{i}.example/{abs(hash(q)) % 97}", "title": f"{q} result {i}", "domain": f"site{i}.example",
            "snippet": f"About {q}", "score": 1.0 - i / 10} for q in queries for i in range(2)]
    return {"results": res, "offers": [], "engines": ["ddg"]}


def fake_fetch(urls, **kw):
    return [{"url": u, "ok": True, "title": "Page", "text": "Facts about the thing.", "offers": []} for u in urls]


async def scenario() -> None:
    with tempfile.TemporaryDirectory(prefix="sabha_search_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        try:
            wr = hub.web_research
            answers = iter([
                {"queries": ["rtx 5090 price india", "rtx 5090 stock"], "mode": "tech"},           # plan
                {"sufficient": False, "gap_reason": "no retailer prices yet", "follow_up_queries": ["rtx 5090 amazon.in"]},
            ])

            async def fake_json(*a, **k):
                return next(answers, None)

            async def fake_text(*a, **k):
                return "Report [1]."

            events: list[tuple[str, dict]] = []
            with patch.object(webtools, "multi_search", fake_multi_search), \
                    patch.object(webtools, "fetch_pages_parallel", fake_fetch), \
                    patch.object(wr, "_llm_json", fake_json), patch.object(wr, "_llm_text", fake_text):
                lines: list[str] = []
                await wr.run("rtx 5090 price", depth="deep", max_rounds=2, save=False,
                             step_cb=lines.append, progress_cb=lambda m, d: events.append((m, d)))
            phases = [d.get("phase") for _, d in events]
            assert phases[:1] == [None] and "search" in phases and "read" in phases and "gap" in phases and phases[-1] == "write", phases
            search1 = next(d for _, d in events if d.get("phase") == "search")
            assert search1["queries"] == ["rtx 5090 price india", "rtx 5090 stock"] and search1["round"] == 1
            gap = next(d for _, d in events if d.get("phase") == "gap")
            assert gap["gap"] == "no retailer prices yet" and gap["queries"] == ["rtx 5090 amazon.in"]
            rounds = [d["round"] for _, d in events if d.get("phase") == "search"]
            assert rounds == [1, 2], rounds
            read = next(d for _, d in events if d.get("phase") == "read")
            assert read["domains"] and all(x.endswith(".example") for x in read["domains"])
            assert len(lines) == len(events), "the plain step callback still gets every line"
            print("PASS  research reports angles, sites, the gap and round 2 as it goes")

            # Inside a live turn those phases become rows under the tool step.
            t = Turn("t_test", text="search", source="text")
            t.step("call_1", "Searching the web", kind="tool")
            sub = _sub_steps(t, "call_1")
            for m, d in events:
                sub(m, d)
            sub.close(True)
            rows = [s for s in t.steps.values() if s.get("parent") == "call_1"]
            assert len(rows) == len(events), (len(rows), len(events))
            assert all(r["state"] == "succeeded" and r["kind"] == "sub" for r in rows), rows
            assert rows[1]["detail"]["queries"] == ["rtx 5090 price india", "rtx 5090 stock"]
            assert _sub_steps(t, "call_1") is sub, "one sub-step tracker per tool call"
            sub(m, {"phase": "write", "secret": "x"})
            assert "secret" not in t.steps[sub.cur]["detail"], "only the drawn fields pass through"
            sub.close(False)
            assert list(t.steps.values())[-1]["state"] == "failed"
            print("PASS  each phase is a row under its tool; the last one closes with the tool")
        finally:
            await hub.close()


def test_search_trace() -> None:
    asyncio.run(scenario())


if __name__ == "__main__":
    test_search_trace()
    print("ALL SEARCH TRACE TESTS PASSED")
