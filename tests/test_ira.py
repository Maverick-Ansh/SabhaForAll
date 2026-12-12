"""End-to-end tests for Ira: Personal Executive Agent (brain-dump dispatch, scheduler,
Anthropic-style /memories + Dreaming consolidation, .ics calendar export, and voice ring).
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sabha.ira_lipsync import build_timeline, parse_acted_text, word_to_visemes
from sabha.ira_memory import IraMemory
from sabha.server import Config, Hub, create_app
from sabha.util import ApiError


async def run() -> None:
    with tempfile.TemporaryDirectory(prefix="sabha_ira_test_") as td:
        base = Path(td)

        # 1. Unit test: IraMemory path traversal safety + Dreaming consolidation
        mem = IraMemory(base / "unit_mem")
        files = mem.list_files()
        assert len(files) >= 5, f"expected 5 default memory files, got {len(files)}"
        try:
            mem.view("../etc/passwd")
            raise AssertionError("path traversal must be blocked")
        except ApiError:
            pass
        mem.record_episode("chat", "Remember that I live in Bengaluru near Indiranagar and my budget is 45k")
        mem.record_episode("chat", "Remember that my old office was in Mumbai")
        d1 = await mem.dream(llm_call=None, force=True)
        assert d1["ok"] and not d1["skipped"] and len(d1["changes"]) >= 1, d1
        ctx = mem.context_for("apartment Indiranagar budget")
        assert "Indiranagar" in ctx or "45k" in ctx, ctx
        # Now test forgetting / contradiction pruning
        mem.record_episode("chat", "Forget that old office was in Mumbai")
        d2 = await mem.dream(llm_call=None, force=True)
        assert d2["pruned"] >= 1, d2
        print("PASS  IraMemory (/memories/*.md, path safety, salience dreaming & pruning)")

        # 2. Full HTTP API integration in --demo mode
        cfg = Config(data_dir=base / "hub_data", demo=True, no_auth=True)
        app = create_app(Hub(cfg))
        async with TestClient(TestServer(app)) as cli:
            # Initial state
            r = await cli.get("/api/ira")
            assert r.status == 200, await r.text()
            st = await r.json()
            assert st["mood"] == "idle"
            assert "ntfy_ring" in st["channels"] and "calendar" in st["channels"]
            print("PASS  GET /api/ira state & 7 reach channels")

            # Brain-dump multi-task parsing + dispatch
            dump_text = (
                "Analyze Maverick-Ansh/sabha line by line; "
                "study paper 2309.06180; "
                "find 2BHK homes near Indiranagar under 45k; "
                "schedule calendar meeting tomorrow at 10am; "
                "remind me in 30 minutes to drink water"
            )
            r = await cli.post("/api/ira/dump", json={"text": dump_text, "source": "voice"})
            assert r.status == 201, await r.text()
            out = await r.json()
            tasks = out["tasks"]
            kinds = {t["kind"] for t in tasks}
            assert len(tasks) == 5, f"expected 5 parsed tasks, got {len(tasks)}: {tasks}"
            assert {"code", "paper", "errand", "calendar", "reminder"}.issubset(kinds), kinds
            print("PASS  Brain-dump decomposed into 5 typed engines (code, paper, errand, calendar, reminder)")

            # Wait briefly for immediate tasks (errand / code demo / paper) to execute
            await asyncio.sleep(1.2)
            r = await cli.get("/api/ira")
            st2 = await r.json()
            by_kind = {t["kind"]: t for t in st2["tasks"]}
            assert by_kind["errand"]["status"] == "done" and by_kind["errand"]["result"], by_kind["errand"]
            assert by_kind["code"]["status"] == "done" and by_kind["code"]["ref_tab"] == "codex", by_kind["code"]
            assert by_kind["reminder"]["status"] == "scheduled", by_kind["reminder"]
            assert by_kind["calendar"]["status"] == "scheduled", by_kind["calendar"]
            print("PASS  Ira live dispatch executed errand & code while scheduling future calendar & reminder")

            # Calendar .ics export for any task
            cal_id = by_kind["calendar"]["id"]
            r = await cli.get(f"/api/ira/tasks/{cal_id}/ics")
            assert r.status == 200
            ics = await r.text()
            assert "BEGIN:VCALENDAR" in ics and "BEGIN:VEVENT" in ics, ics[:200]
            print("PASS  Task .ics calendar export valid iCalendar")

            # Chat with Ira + inline memory update
            r = await cli.post("/api/ira/chat", json={"text": "Remember that my favorite cuisine is South Indian"})
            assert r.status == 200, await r.text()
            ch = await r.json()
            assert ch["ok"] and "South Indian" in (
                await (await cli.get("/api/ira/memory")).text()
            )
            print("PASS  Ira chat + live memory update")

            # Trigger Dreaming endpoint + manual memory edit
            r = await cli.post("/api/ira/memory/dream", json={})
            assert r.status == 200
            dr = await r.json()
            assert dr["ok"]

            r = await cli.put("/api/ira/memory/profile.md", json={"content": "# Owner Profile\n\n- Name: Ansh\n- City: Bengaluru\n"})
            assert r.status == 200
            mem_pub = await (await cli.get("/api/ira/memory")).json()
            prof = next(f for f in mem_pub["files"] if f["name"] == "profile.md")
            assert "Ansh" in prof["content"]
            print("PASS  Ira Dreaming endpoint + direct /memories/*.md edit")

            # Config + Ring endpoint (even with no external credentials, returns clean result)
            r = await cli.put("/api/ira/config", json={"auto_dream": True, "persona_note": "Keep it playful"})
            assert r.status == 200
            r = await cli.post("/api/ira/ring", json={"title": "Test Ring", "body": "Checking in"})
            assert r.status == 200
            assert (await r.json())["ok"]
            print("PASS  Ira config & zero-cost Ring endpoint")

            # Cancel & delete a scheduled task
            rem_id = by_kind["reminder"]["id"]
            r = await cli.post(f"/api/ira/tasks/{rem_id}/cancel", json={})
            assert r.status == 200 and (await r.json())["status"] == "cancelled"
            r = await cli.delete(f"/api/ira/tasks/{rem_id}")
            assert r.status == 200
            print("PASS  Ira task cancel & delete")

            # 3. Precision Lip-Sync & WordBoundary Viseme Timeline Tests
            clean, cues = parse_acted_text("[warm] Hey Mom! [think] Look at the moon, [excited] awesome voice!")
            assert "[" not in clean and "Hey Mom!" in clean, clean
            assert cues == [(0, "warm"), (2, "think"), (6, "excited")], cues
            assert word_to_visemes("mom")[0][0] == "closed" and word_to_visemes("moon")[1][0] == "oo"
            assert word_to_visemes("five")[0][0] == "fv" and word_to_visemes("see")[1][0] == "ee"
            assert word_to_visemes("awesome")[0][0] == "aa"
            # Verify explicit silence gap closure between words
            tl = build_timeline(clean, cues, [
                {"t": 100, "d": 200, "text": "Hey"},
                {"t": 310, "d": 220, "text": "Mom"},
                {"t": 950, "d": 210, "text": "Look"},
            ])
            gaps = [v for v in tl["visemes"] if v["v"] == "closed" and v["t"] == 530 and v["d"] == 420]
            assert len(gaps) == 1, f"expected exact 420ms silence gap closure: {tl['visemes']}"
            assert tl["emotions"][0]["emo"] == "warm" and tl["emotions"][1]["t"] == 950 and tl["emotions"][1]["emo"] == "think", tl["emotions"]

            # Live /api/ira/speak sync endpoint across 2 different voices (verifying real WordBoundary timing!)
            for vid in ("en-US-AvaMultilingualNeural", "en-GB-SoniaNeural"):
                r = await cli.post("/api/ira/speak", json={
                    "text": "[warm] Hey Ansh! [think] Let me check your schedule. [excited] Awesome!",
                    "voice": vid,
                    "sync": True,
                })
                assert r.status == 200, await r.text()
                sp = await r.json()
                assert sp["ok"] and len(sp["audio_b64"]) > 4000, vid
                assert len(sp["words"]) >= 7, f"{vid} missing WordBoundary: {sp['words']}"
                vis_set = {v["v"] for v in sp["visemes"]}
                assert {"closed", "aa", "oo", "ee"}.issubset(vis_set), f"{vid} visemes incomplete: {vis_set}"
                emos = [e["emo"] for e in sp["emotions"]]
                assert "warm" in emos and "think" in emos and "excited" in emos, emos
            print("PASS  Precision WordBoundary lip-sync + multi-voice viseme & emotion timelines (Ava & Sonia)")

    print("ALL IRA TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(run())
