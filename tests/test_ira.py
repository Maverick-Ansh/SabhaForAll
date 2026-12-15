"""End-to-end tests for Ira: Personal Executive Agent (brain-dump dispatch, scheduler,
Anthropic-style /memories + Dreaming consolidation, .ics calendar export, and voice ring).
"""

from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
from unittest.mock import patch
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sabha.ira_lipsync import build_timeline, detect_sentence_emotion, parse_acted_text, word_to_visemes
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
        hub = Hub(cfg)
        app = create_app(hub)
        async with TestClient(TestServer(app)) as cli:
            # Initial state
            r = await cli.get("/api/ira")
            assert r.status == 200, await r.text()
            st = await r.json()
            assert st["mood"] == "idle"
            assert "ntfy_ring" in st["channels"] and "calendar" in st["channels"]
            print("PASS  GET /api/ira state & 7 reach channels")

            assert {"call", "twilio", "webhook", "discord", "slack", "telegram", "email"} <= st["channels"].keys()
            for route, field in (("agenda", "events"), ("inbox", "messages")):
                result = await (await cli.get("/api/ira/" + route)).json()
                assert result == {"ok": False, "configured": False, field: []}, result
            brief = await (await cli.get("/api/ira/brief")).json()
            assert brief["greeting"] and "[warm]" in brief["spoken_script"]
            assert not brief["upcoming_events"] and not brief["unread_emails"]
            assert "approvals" in brief and "memory_highlights" in brief
            for name in ("gmail", "calendar", "telegram", "twilio", "ntfy", "discord", "slack", "webhook"):
                result = await (await cli.post("/api/ira/connectors/test", json={"channel": name})).json()
                assert not result["ok"] and result["channel"] == name and result["message"]
            print("PASS  Daily brief, unlinked feeds and missing credentials")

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

            # Clean slate, session history, recurring routines, pause/resume & clear-done
            st_sess = await (await cli.get("/api/ira")).json()
            assert st_sess["active_session_id"] and len(st_sess["sessions"]) >= 1 and len(st_sess["chat"]) >= 2
            first_sid = st_sess["active_session_id"]
            clean_st = await (await cli.post("/api/ira/sessions/clean", json={})).json()
            assert clean_st["active_session_id"] == "" and clean_st["chat"] == []
            assert any(s["id"] == first_sid for s in clean_st["sessions"])
            # New chat after clean slate spawns a second session
            r = await cli.post("/api/ira/chat", json={"text": "Fresh topic on a clean slate"})
            assert r.status == 200
            st_after = await (await cli.get("/api/ira")).json()
            second_sid = st_after["active_session_id"]
            assert second_sid and second_sid != first_sid and len(st_after["sessions"]) >= 2
            # Re-open first session and verify its transcript returns
            reopened = await (await cli.post(f"/api/ira/sessions/{first_sid}/open", json={})).json()
            assert reopened["active_session_id"] == first_sid and len(reopened["chat"]) >= 2
            # Delete second session
            after_del = await (await cli.delete(f"/api/ira/sessions/{second_sid}")).json()
            assert all(s["id"] != second_sid for s in after_del["sessions"])
            # Recurring routine pause/resume + clear-done preserves scheduled routines
            reg_res = await cli.post("/api/ira/tasks", json={
                "title": "Daily arXiv scan", "kind": "research", "recur": "daily", "delay_minutes": 60,
            })
            assert reg_res.status == 201
            reg = await reg_res.json()
            assert reg["status"] == "scheduled" and reg["recur"] == "daily"
            paused = await (await cli.post(f"/api/ira/tasks/{reg['id']}/pause", json={})).json()
            assert paused["status"] == "paused"
            resumed = await (await cli.post(f"/api/ira/tasks/{reg['id']}/resume", json={})).json()
            assert resumed["status"] == "scheduled"
            cleared = await (await cli.post("/api/ira/tasks/clear-done", json={})).json()
            assert cleared["ok"] and cleared["removed"] >= 1
            st_final = await (await cli.get("/api/ira")).json()
            assert any(t["id"] == reg["id"] and t["status"] == "scheduled" for t in st_final["tasks"])
            assert st_final["counts"]["regular"] >= 1
            print("PASS  Clean slate, session history, recurring pause/resume & clear-done")

            # 3. Precision Lip-Sync & WordBoundary Viseme Timeline Tests
            clean, cues = parse_acted_text("[warm] Hey Mom! [think] Look at the moon, [excited] awesome voice!")
            assert "[" not in clean and "Hey Mom!" in clean, clean
            assert cues == [(0, "warm"), (2, "think"), (6, "excited")], cues
            # The face rig acts 13 moods; aliases normalise, unknown tags stay plain text.
            clean2, cues2 = parse_acted_text("[surprised] Whoa! [caring] Oh no. [laughing] Haha [proud] nice [bogus] ok")
            assert [e for _, e in cues2] == ["surprised", "concerned", "laugh", "proud"], cues2
            assert "bogus" in clean2 and "[" not in clean2, clean2
            assert detect_sentence_emotion("Sorry, that sounds rough.") == "concerned"
            assert detect_sentence_emotion("Congrats, you nailed it!") == "proud"
            assert detect_sentence_emotion("Wow, no way") == "surprised"
            assert detect_sentence_emotion("Let me check that") == "think"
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

            # Speech data is reused, while acting cues are specific to this request.
            with patch("edge_tts.Communicate") as synth:
                class FakeSpeech:
                    async def stream(self):
                        yield {"type": "audio", "data": b"mp3"}
                        yield {"type": "WordBoundary", "offset": 0, "duration": 1000000, "text": "Hello"}

                synth.return_value = FakeSpeech()
                for mood in ("warm", "focused"):
                    res = await cli.post("/api/ira/speak", json={"text": f"[{mood}] Hello", "rate": "-10%", "sync": True})
                    payload = await res.json()
                    assert payload["emotions"][0]["emo"] == mood and payload["rate"] == "-10%"
                assert synth.call_count == 1 and synth.call_args.kwargs["rate"] == "-10%"
                res = await cli.post("/api/ira/speak", json={"text": "Hello", "rate": "+10%"})
                assert await res.read() == b"mp3" and synth.call_count == 2
                for i in range(65):
                    await hub.ira.synthesize_speech_sync(f"Test {i}")
                assert len(hub.ira._speech_cache) == 64
                await hub.ira.synthesize_speech_sync("Hello", rate="-10%")
                assert synth.call_count == 68
                assert (await cli.post("/api/ira/speak", json={"text": "Hello", "rate": "bad"})).status == 400
            print("PASS  Rate-aware speech cache, eviction and independent acting cues")

            # The voice service sometimes drops the connection before any audio: a retry recovers it,
            # and a real outage is a clean 503 (the page then falls back to browser speech).
            with patch("edge_tts.Communicate") as synth:
                tries = []

                class FlakySpeech:
                    async def stream(self):
                        tries.append(1)
                        if len(tries) < 3:
                            raise ConnectionError("closed before audio (1006)")
                        yield {"type": "audio", "data": b"mp3-after-retry"}

                synth.return_value = FlakySpeech()
                sp = await (await cli.post("/api/ira/speak", json={"text": "Retry me please", "sync": True})).json()
                assert base64.b64decode(sp["audio_b64"]) == b"mp3-after-retry" and len(tries) == 3, tries

                class DeadSpeech:
                    async def stream(self):
                        raise ConnectionError("service down")
                        yield {}

                synth.return_value = DeadSpeech()
                res = await cli.post("/api/ira/speak", json={"text": "Nobody home", "sync": True})
                assert res.status == 503 and "voice" in (await res.json())["error"], await res.text()
            print("PASS  Neural voice retries dropped connections; outage is a clean 503")

            secret = "unique-secret-1234"
            url = "https://example.invalid/" + secret
            body = {"email": {"user": "ira@gmail.com", "password": secret},
                    "calendar": {"ics_url": url}, "owner": {"name": "Owner", "tz": "Asia/Kolkata"},
                    "call": {"twilio_sid": "AC123", "twilio_token": secret, "twilio_from": "+100", "to": "+101"},
                    "ntfy": {"topic": secret}, "hooks": {"discord_webhook": url, "slack_webhook": url,
                    "webhook_url": url, "webhook_token": secret}, "contacts": [{"name": "Alex"}],
                    "rules": "Ask before booking", "config": {"speech_rate": "+10%"}}
            res = await cli.put("/api/ira/connectors", json=body)
            assert res.status == 200 and secret not in await res.text()
            state = await res.json()
            assert state["fields"]["email"]["host"] == "smtp.gmail.com" and state["fields"]["email"]["port"] == "587"
            assert state["mail"]["imap_host"] == "imap.gmail.com" and state["contacts"] == body["contacts"]
            assert state["rules"] == body["rules"] and state["config"]["speech_rate"] == "+10%"
            assert state["channels"]["ntfy_ring"]["hint"] == "…1234"
            await cli.put("/api/ira/connectors", json={"email": {"password": ""}})
            assert hub.notifier.ch("email")["password"] == secret
            assert secret not in await (await cli.get("/api/ira")).text()
            event = {"title": "Review", "start": "2027-01-02T11:00+05:30"}
            with patch("sabha.personal.agenda.upcoming", return_value=[event]), \
                    patch("sabha.personal.mail.inbox", return_value=[{"unread": True}, {"unread": False}]):
                brief = await (await cli.get("/api/ira/brief")).json()
                assert brief["counts"]["unread"] == 1 and brief["upcoming_events"] == [event]
                assert "Review" in brief["spoken_script"]
                summary = await (await cli.post("/api/ira/chat", json={"context": "inbox"})).json()
                assert "1 unread out of 2" in summary["message"]["text"]
                for name in ("gmail", "calendar", "twilio"):
                    res_t = await (await cli.post("/api/ira/connectors/test", json={"channel": name})).json()
                    assert res_t["ok"], res_t
                    if name == "calendar":
                        assert "1 upcoming event" in res_t["message"] and "Review" in res_t["message"], res_t
                # Verify Ira chat injects live calendar events into the LLM prompt so she never hallucinates
                captured_prompts = []
                async def fake_llm(sys_p, usr_p, **_kw):
                    captured_prompts.append(usr_p)
                    return "[focused] You have Review on your calendar."
                with patch.object(hub.ira, "_llm", side_effect=fake_llm):
                    chat_cal = await (await cli.post("/api/ira/chat", json={"text": "give me today's schedule"})).json()
                    assert chat_cal["ok"] and captured_prompts and "Review" in captured_prompts[0], captured_prompts
                    assert "CALENDAR AGENDA (LIVE" in captured_prompts[0]
            # webcal:// URLs normalize to https://, and non-iCal HTML pages fail clearly instead of silently returning empty
            res_wc = await cli.put("/api/ira/connectors", json={"calendar": {"ics_url": "webcal://example.invalid/cal.ics"}})
            assert res_wc.status == 200 and hub.personal.cfg["calendar"]["ics_url"] == "https://example.invalid/cal.ics"
            with patch("sabha.personal.agenda.upcoming", side_effect=ValueError("URL did not return a valid iCal (.ics) feed")):
                bad_cal = await (await cli.post("/api/ira/connectors/test", json={"channel": "calendar"})).json()
                assert not bad_cal["ok"] and "iCal" in bad_cal["message"], bad_cal
            # Portable Vault export & import restores Calendar + connections onto a fresh box with zero Kaggle secrets
            v_res = await cli.get("/api/ira/vault/export")
            assert v_res.status == 200
            vault_bundle = await v_res.json()
            assert vault_bundle["personal"]["calendar"]["ics_url"] == "https://example.invalid/cal.ics"
            fresh_cfg = Config(data_dir=base / "fresh_box_data", demo=True, no_auth=True)
            fresh_hub = Hub(fresh_cfg)
            try:
                assert not fresh_hub.ira.channels_status()["calendar"]["ok"]
                restored_snap = fresh_hub.ira.import_vault(vault_bundle)
                assert restored_snap["channels"]["calendar"]["ok"]
                assert fresh_hub.personal.cfg["calendar"]["ics_url"] == "https://example.invalid/cal.ics"
                assert restored_snap["owner"]["name"] == "Owner"
                assert restored_snap["contacts"] == body["contacts"]
            finally:
                fresh_hub.store.close()
            print("PASS  Portable Vault export/import restores Calendar & connections with zero Kaggle secrets")
            with patch("sabha.personal.mail.inbox", side_effect=OSError(secret)):
                res = await cli.post("/api/ira/connectors/test", json={"channel": "gmail"})
                assert not (await res.json())["ok"] and secret not in await res.text()
            print("PASS  Connector updates, Gmail defaults, masked snapshot, sync and offline failures")

        # Rebooting Hub starts on a clean slate while preserving saved sessions in sidebar
        hub2 = Hub(cfg)
        try:
            snap2 = hub2.ira.snapshot()
            assert snap2["active_session_id"] == "" and snap2["chat"] == []
            assert any(s["id"] == first_sid for s in snap2["sessions"])
            print("PASS  Fresh hub boot opens on clean slate with saved sessions intact")
        finally:
            hub2.store.close()

    print("ALL IRA TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(run())
