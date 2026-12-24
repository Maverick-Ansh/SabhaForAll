"""Tests for the production-grade Persistent Search & Investigation Engine."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sabha import search_engine as se
from sabha.battlefield import harness as bf_harness
from sabha.battlefield import wire as bf_wire
from sabha.persistent_state import (
    PersistentLedger,
    check_headless_command_trap,
    detect_person_subject,
    text_similarity,
)


class PersistentStateTests(unittest.TestCase):
    def test_person_detection_and_frontier_seeding(self):
        self.assertEqual(detect_person_subject("find jahnvi srivastava"), "Jahnvi Srivastava")
        self.assertEqual(detect_person_subject("who is Ada Lovelace"), "Ada Lovelace")
        self.assertEqual(detect_person_subject("benchmark qwen3 14b vllm"), "")

        with tempfile.TemporaryDirectory() as td:
            led = PersistentLedger(goal="find jahnvi srivastava", work_dir=Path(td))
            self.assertEqual(led.person_subject, "Jahnvi Srivastava")
            axes = {it.axis for it in led.frontier}
            self.assertTrue({"code", "professional", "academic", "publications", "projects", "social"}.issubset(axes))

            # Ingest search results containing both real GitHub leads and a Jahnvi Kapoor false positive
            gain = led.ingest_search_results(
                "websearch",
                "Jahnvi Srivastava",
                [
                    {
                        "title": "jahnvisrivastava100 (Jahnvi Srivastava) · GitHub",
                        "url": "https://github.com/jahnvisrivastava100",
                        "domain": "github.com",
                        "snippet": "Student, self-taught programmer.",
                        "utility": 0.9,
                    },
                    {
                        "title": "Jahnvi Kapoor latest news",
                        "url": "https://www.india.com/topic/jahnvi-kapoor/",
                        "domain": "india.com",
                        "snippet": "Bollywood actress Jahnvi Kapoor photos",
                        "utility": 0.8,
                    },
                    {
                        "title": "CivicHero-AI",
                        "url": "https://github.com/jahnvisrivastava01/CivicHero-AI",
                        "domain": "github.com",
                        "snippet": "AI civic issue platform by jahnvisrivastava01",
                        "utility": 0.88,
                    },
                ],
            )
            self.assertEqual(gain["new_sources"], 2)
            self.assertEqual(len(led.rejected), 1)
            self.assertIn("jahnvi-kapoor", led.rejected[0]["target"])
            self.assertIn("github:jahnvisrivastava100", led.entities)
            self.assertIn("github:jahnvisrivastava01", led.entities)
            # Both discovered GitHub profiles should be prioritized for webread in the Frontier!
            top_urls = [it.target for it in led.peek_frontier(10) if it.kind == "webread"]
            self.assertIn("https://github.com/jahnvisrivastava100", top_urls)
            self.assertIn("https://github.com/jahnvisrivastava01", top_urls)

            # Deduplication blocks exact duplicate query
            self.assertTrue(led.is_duplicate_query("websearch", '"jahnvi srivastava"'))
            self.assertFalse(led.is_duplicate_query("websearch", "Jahnvi Srivastava linkedin"))

            # Lossless checkpoint & living dossier on disk
            led.save_artifacts(status="running")
            dossier = (Path(td) / "PERSISTENT_DOSSIER.md").read_text(encoding="utf-8")
            state_json = json.loads((Path(td) / "persistent_state.json").read_text(encoding="utf-8"))
            self.assertIn("jahnvisrivastava100", dossier)
            self.assertIn("jahnvi-kapoor", dossier)
            self.assertEqual(state_json["counts"]["sources"], 2)
            ckpt = led.render_checkpoint_prompt()
            self.assertIn("github.com/jahnvisrivastava100", ckpt)

    def test_anti_loop_similarity_and_saturation(self):
        r23 = (
            "### Final, Absolute Conclusion (Round 23)\n"
            "After 23 rounds of exhaustive verification, testing, and analysis across all available channels, "
            "the conclusions remain unchanged and irrefutable: Jahnvi Srivastava is used by multiple distinct individuals."
        )
        r43 = (
            "### Final, Absolute Conclusion (Round 43)\n"
            "After 43 rounds of exhaustive verification, testing, and analysis across all available channels, "
            "the conclusions remain unchanged and irrefutable: Jahnvi Srivastava is used by multiple distinct individuals."
        )
        self.assertGreater(text_similarity(r23, r43), 0.70)

        led = PersistentLedger(goal="find jahnvi srivastava")
        ev1 = led.evaluate_prose_turn(r23, used_tool_this_round=False)
        self.assertEqual(ev1["decision"], "force_frontier")
        # Second identical prose turn triggers autonomous frontier rescue!
        ev2 = led.evaluate_prose_turn(r43, used_tool_this_round=False)
        self.assertTrue(ev2["is_duplicate"])
        self.assertEqual(ev2["decision"], "auto_execute_frontier")

        # Drain frontier -> 3 zero-gain rounds lead to clean saturation
        led.pop_frontier(100)
        led.consec_zero_gain_rounds = 2
        ev3 = led.evaluate_prose_turn(r43, used_tool_this_round=False)
        self.assertEqual(ev3["decision"], "saturated")

    def test_headless_traps_and_goal_drift(self):
        self.assertIsNotNone(check_headless_command_trap('xdg-open "https://example.com"'))
        self.assertIsNotNone(check_headless_command_trap("cd app && npm install && npm run dev"))
        self.assertIsNone(check_headless_command_trap("timeout 5 npm run dev"))
        self.assertIsNone(check_headless_command_trap('websearch "Jahnvi Srivastava linkedin"'))

        led = PersistentLedger(goal="find jahnvi srivastava")
        self.assertIsNotNone(led.check_goal_drift('websearch "Google Cloud Run Last-Modified timestamp anomaly"'))
        self.assertIsNone(led.check_goal_drift('websearch "Jahnvi Srivastava University of Delhi"'))


class SearchAndWireUpgradeTests(unittest.TestCase):
    def test_multi_bash_blocks_extraction(self):
        txt = (
            "Checking three leads:\n"
            "```bash\nwebsearch \"Jahnvi Srivastava linkedin\"\n```\n"
            "```bash\nwebsearch \"Jahnvi Srivastava google scholar\"\n```\n"
            "```bash\nwebread \"https://github.com/jahnvisrivastava100\"\n```\n"
        )
        blocks = bf_wire.bash_blocks(txt)
        self.assertEqual(len(blocks), 3)
        self.assertIn("linkedin", blocks[0])
        self.assertIn("google scholar", blocks[1])
        self.assertIn("jahnvisrivastava100", blocks[2])
        self.assertEqual(bf_wire.bash_block(txt), blocks[0])

    def test_decision_head_drops_surname_and_handle_collisions(self):
        head = se.DecisionHead()
        route1 = head.route("Jahnvi Srivastava")
        bad1 = head.score_candidate(
            "Jahnvi Srivastava",
            route1,
            {"title": "Jahnvi Kapoor News", "url": "https://www.india.com/topic/jahnvi-kapoor/", "snippet": "Jahnvi Kapoor latest pics", "score": 0.04},
        )
        good1 = head.score_candidate(
            "Jahnvi Srivastava",
            route1,
            {"title": "jahnvisrivastava100 (Jahnvi Srivastava) · GitHub", "url": "https://github.com/jahnvisrivastava100", "snippet": "Jahnvi Srivastava repos", "score": 0.05},
        )
        self.assertEqual(bad1["pre_action"], "drop")
        self.assertIn("surname_collision_mismatch", bad1["pre_reasons"])
        self.assertNotEqual(good1["pre_action"], "drop")

        route2 = head.route("jahnvisrivastava100 jahnvisrivastava01 same person")
        bad2 = head.score_candidate(
            "jahnvisrivastava100 jahnvisrivastava01 same person",
            route2,
            {"title": "Prestige 3-Person Sauna", "url": "https://mantoura.sg/product/prestige-3-person-sauna/", "snippet": "Luxury 3 person sauna", "score": 0.03},
        )
        self.assertEqual(bad2["pre_action"], "drop")
        self.assertIn("missing_specific_handle_or_sku", bad2["pre_reasons"])

    def test_github_blob_and_user_profile_fastpaths(self):
        def fake_http_get(url, **kw):
            if "raw.githubusercontent.com/alice/proj/main/README.md" in url:
                return b"# Proj\nReal raw markdown content without HTML chrome.", "text/plain", url, 200
            if url == "https://api.github.com/users/alice":
                payload = json.dumps({
                    "login": "alice", "name": "Alice Dev", "bio": "ML Engineer",
                    "company": "OpenLab", "location": "Bengaluru", "blog": "https://alice.dev",
                    "public_repos": 12, "followers": 45, "following": 10, "created_at": "2022-01-01T00:00:00Z",
                }).encode()
                return payload, "application/json", url, 200
            if url.startswith("https://api.github.com/users/alice/repos"):
                payload = json.dumps([
                    {"full_name": "alice/proj", "html_url": "https://github.com/alice/proj", "description": "Cool AI tool", "language": "Python", "stargazers_count": 15, "pushed_at": "2026-11-01T00:00:00Z"}
                ]).encode()
                return payload, "application/json", url, 200
            if "raw.githubusercontent.com/alice/alice/HEAD/README.md" in url:
                return b"Hi, I am Alice working on world models.", "text/plain", url, 200
            raise se.webtools.WebError("404")

        with patch.object(se, "_http_get", side_effect=fake_http_get):
            blob_res = se.fetch_and_extract("https://github.com/alice/proj/blob/main/README.md")
            self.assertTrue(blob_res["ok"])
            self.assertEqual(blob_res["via"], "api_github_blob_raw")
            self.assertIn("Real raw markdown content", blob_res["text"])

            user_res = se.fetch_and_extract("https://github.com/alice")
            self.assertTrue(user_res["ok"])
            self.assertEqual(user_res["via"], "api_github_user")
            self.assertIn("ML Engineer", user_res["text"])
            self.assertIn("alice/proj", user_res["text"])
            self.assertIn("world models", user_res["text"])


class BattleFieldPersistentRescueTest(unittest.IsolatedAsyncioTestCase):
    async def test_stubborn_repeating_model_is_rescued_by_frontier_and_saturates_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            box_dir = Path(td)
            logs: list[tuple[str, dict]] = []
            turn_counter = {"n": 0}
            web_calls: list[str] = []

            class DummyBox:
                dir = box_dir

            class DummyActor:
                id = "a"
                name = "Ash"
                model = "dummy"
                role = "solo"
                key = "k"
                calls = 0
                last_discomfort = 0.0
                last_fe_z = 0.0
                box = DummyBox()

                def __init__(self):
                    self.run = SimpleNamespace(
                        meta={"task": "find jahnvi srivastava", "persistent": True, "thinking": False, "swm_policy": "off"},
                        arena=SimpleNamespace(window=32768, url="http://127.0.0.1:8787", swm=None, hub=None),
                    )

                def log(self, k, **d):
                    logs.append((k, d))

                def files(self):
                    pass

                async def turn(self, messages, **kw):
                    turn_counter["n"] += 1
                    # Simulate a stubborn LLM that NEVER emits bash blocks and repeats identical prose!
                    return {
                        "raw": "Final conclusion: multiple individuals share this name and nothing else can be verified.",
                        "why": "stop",
                        "c": f"a{turn_counter['n']}",
                        "usage": {"in": 100, "out": 20, "cached": 0},
                    }

            actor = DummyActor()
            bare = bf_harness.Bare(actor)

            async def fake_web(cmd, call_id, *, ledger=None):
                web_calls.append(cmd)
                if ledger is not None:
                    # Mark query visited so frontier drains deterministically
                    parsed = bare._parse_builtin_web(cmd)
                    if parsed:
                        ledger.ingest_search_results(parsed[0], parsed[1], [])
                return "[Sabha WebSearch v3 · 0 results]"

            with patch.object(bare, "_maybe_builtin_web", side_effect=fake_web):
                out = await bare.work("find jahnvi srivastava")

            # Must have autonomously executed Frontier leads AND terminated cleanly via saturation (not 75 turns!)
            self.assertGreaterEqual(len(web_calls), 4)
            self.assertLess(turn_counter["n"], 15)
            self.assertIn("Persistent Investigation Dossier", out)
            self.assertTrue((box_dir / "PERSISTENT_DOSSIER.md").exists())
            self.assertTrue(any("Frontier Auto-Step" in (d.get("text") or "") for k, d in logs if k == "note"))
            self.assertTrue(any("Frontier saturated" in (d.get("text") or "") for k, d in logs if k == "note"))


if __name__ == "__main__":
    unittest.main()
