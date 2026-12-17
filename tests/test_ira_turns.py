"""Live Ira turns: streamed answer text, visible steps, cancel, reconnect and the safe-text filter.

Runs a real hub (not demo) against a scripted fake OpenAI-compatible streaming model.
Run: python -m pytest -q tests/test_ira_turns.py   (or: python tests/test_ira_turns.py)
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
import tempfile
import time
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sabha.ira_turns import SafeText, choose_lane  # noqa: E402
from sabha.server import Config, Hub, create_app  # noqa: E402

SEEN: list[dict] = []



def no_ack(text: str) -> str:
    """Agent-lane turns open with an instant acknowledgement; strip it to compare the model's own words."""
    from sabha.ira import ACKS
    for a in sorted({x for v in ACKS.values() for x in v}, key=len, reverse=True):
        if text.startswith(a):
            return text[len(a):].lstrip()
    return text

def _chunk(delta: dict) -> bytes:
    return f"data: {json.dumps({'choices': [{'index': 0, 'delta': delta}]})}\n\n".encode()


async def fake_chat(request):
    body = await request.json()
    SEEN.append(body)
    msgs = body["messages"]
    last = msgs[-1]
    content = last.get("content") or ""
    user_text = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
    user_text = user_text.rsplit("OWNER:", 1)[-1]  # the agent prompt carries recent chat; read the newest line only
    pieces: list[tuple[dict, float]] = []
    if last["role"] == "tool":
        for w in "You told me you prefer INR prices, so I will quote in rupees.".split(" "):
            pieces.append(({"content": w + " "}, 0.02))
    elif "TOOLTEST" in user_text and body.get("tools"):
        pieces = [({"content": "Let me check. "}, 0.02),
                  ({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                    "function": {"name": "memory_search", "arguments": ""}}]}, 0.02),
                  ({"tool_calls": [{"index": 0, "function": {"arguments": json.dumps({"query": "currency"})}}]}, 0.02)]
    elif "SAVETEST" in user_text and body.get("tools"):
        pieces = [({"tool_calls": [{"index": 0, "id": "call_s", "type": "function", "function": {
            "name": "memory_upsert", "arguments": json.dumps({"file": "preferences.md", "line": "Prefers window seats"})}}]}, 0.01)]
    elif "SLOWTEST" in user_text:
        for i in range(60):
            pieces.append(({"content": f"word{i} "}, 0.05))
    elif "LEAKTEST" in user_text:
        raw = "Sure.<think>SECRET plan</think> Visible one.<tool_call>{\"name\":\"x\",\"arguments\":{}}</tool_call> Visible two."
        cut = sorted(random.Random(7).sample(range(1, len(raw)), 14))
        parts = [raw[a:b] for a, b in zip([0, *cut], [*cut, len(raw)])]
        pieces = [({"content": p}, 0.005) for p in parts]
    else:
        for w in "[warm] Hello there! It is lovely to hear from you today.".split(" "):
            pieces.append(({"content": w + " "}, 0.03))
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(request)
    for delta, pause in pieces:
        await resp.write(_chunk(delta))
        await asyncio.sleep(pause)
    await resp.write(b"data: [DONE]\n\n")
    await resp.write_eof()
    return resp


async def fake_models(request):
    return web.json_response({"object": "list", "data": [{"id": "deep"}]})


async def read_sse(resp, stop_after: int | None = None) -> list[dict]:
    events = []
    buf = b""
    async for chunk in resp.content.iter_any():
        buf += chunk
        while b"\n\n" in buf:
            frame, buf = buf.split(b"\n\n", 1)
            for line in frame.decode().splitlines():
                if line.startswith("data: "):
                    ev = json.loads(line[6:])
                    ev["_t"] = time.perf_counter()
                    events.append(ev)
            if events and events[-1]["type"] == "ira.end":
                return events
            if stop_after is not None and len(events) >= stop_after:
                return events
    return events


async def scenario() -> None:
    fake = web.Application()
    fake.router.add_post("/v1/chat/completions", fake_chat)
    fake.router.add_get("/v1/models", fake_models)
    with tempfile.TemporaryDirectory(prefix="sabha_turns_") as td:
        async with TestServer(fake) as fs:
            hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
            async with TestClient(TestServer(create_app(hub))) as cli:
                m = hub.models.create({"name": "deep", "kind": "chat", "base_url": str(fs.make_url("/v1")), "served_name": "deep"})
                hub.store.models[m["id"]]["status"] = "ready"

                # 1. Fast lane: conversational turn, no tools sent, first text long before the end.
                r = await cli.post("/api/ira/turns", json={"text": "hey, how are you?", "source": "text"})
                assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
                evs = await read_sse(r)
                types = [e["type"] for e in evs]
                assert types[0] == "ira.turn" and types[-1] == "ira.end", types
                deltas = [e for e in evs if e["type"] == "ira.delta"]
                end = evs[-1]
                assert deltas and end["payload"]["state"] == "done", end
                assert end["payload"]["lane"] == "fast", end["payload"]
                assert SEEN[-1].get("tools") is None, "fast lane must not send tools"
                text = "".join(d["payload"]["text"] for d in deltas)
                assert "Hello there" in text
                assert end["payload"]["message"]["text"].strip() == text.strip()
                # first visible words at least 200 ms before the end on a ~330 ms fake stream
                assert end["at_ms"] - deltas[0]["at_ms"] >= 200, (deltas[0]["at_ms"], end["at_ms"])
                assert [e["n"] for e in evs] == sorted(e["n"] for e in evs)
                print("PASS  fast lane streams from the first words, no tools, canonical text matches")

                # 2. Agent lane with a tool: lead-in streamed, tool step visible running -> succeeded, answer streamed.
                hub.ira.memory.add_line("preferences.md", "Prefers INR prices")
                r = await cli.post("/api/ira/turns", json={"text": "TOOLTEST what currency do I like?"})
                evs = await read_sse(r)
                steps = [e["payload"] for e in evs if e["type"] == "ira.step"]
                tool_states = [s["state"] for s in steps if s.get("kind") == "tool"]
                assert tool_states[:1] == ["running"] and tool_states[-1] == "succeeded", steps
                assert any("Searching memory" in s["label"] for s in steps), steps
                text = "".join(e["payload"]["text"] for e in evs if e["type"] == "ira.delta")
                from sabha.ira import ACKS
                ack = next((a for a in ACKS["default"] if text.startswith(a)), "")
                assert ack, f"an instant acknowledgement comes first: {text!r}"
                assert "INR" in text and text.lower().count("let me check") <= 1, text
                assert text[len(ack):].strip().startswith("You told me"), "the model's own lead-in echo is dropped"
                first_delta = next(e for e in evs if e["type"] == "ira.delta")
                tool_running = next(e for e in evs if e["type"] == "ira.step" and e["payload"].get("kind") == "tool")
                assert first_delta["n"] < tool_running["n"], "lead-in text must be visible before the tool runs"
                end = evs[-1]["payload"]
                assert end["state"] == "done" and end["lane"] == "agent"
                assert end["message"]["tool_trace"][0]["tool"] == "memory_search"
                print("PASS  agent lane: lead-in, live tool step, streamed answer, trace in final message")

                # 3. Hidden reasoning and inline tool markup never leak, at any split.
                r = await cli.post("/api/ira/turns", json={"text": "LEAKTEST please explain quickly"})
                evs = await read_sse(r)
                text = "".join(e["payload"]["text"] for e in evs if e["type"] == "ira.delta")
                assert "SECRET" not in text and "tool_call" not in text and "<" not in text, text
                assert "Visible one." in text and "Visible two." in text, text
                print("PASS  no hidden reasoning or tool markup in published text")

                # 4. Memory write receipt only for a committed write.
                r = await cli.post("/api/ira/turns", json={"text": "SAVETEST note this"})
                evs = await read_sse(r)
                notes = [e["payload"] for e in evs if e["type"] == "ira.note"]
                assert notes and notes[0]["status"] == "saved" and notes[0]["text"] == "Prefers window seats", notes
                r = await cli.post("/api/ira/turns", json={"text": "SAVETEST note this again"})
                evs = await read_sse(r)
                notes = [e["payload"] for e in evs if e["type"] == "ira.note"]
                assert notes and notes[0]["status"] == "duplicate", notes
                print("PASS  note receipts: saved once, duplicate never re-drawn")

                # 5. Reconnect: drop the socket mid-answer, follow again from the cursor, nothing lost or repeated.
                r = await cli.post("/api/ira/turns", json={"text": "SLOWTEST tell me a story"})
                tid = r.headers["X-Ira-Turn"]
                first = await read_sse(r, stop_after=6)
                r.close()
                cursor = first[-1]["n"]
                r2 = await cli.get(f"/api/ira/turns/{tid}?after={cursor}")
                rest = await read_sse(r2)
                ns = [e["n"] for e in first + rest]
                assert ns == list(range(1, len(ns) + 1)), ns
                assert rest[-1]["type"] == "ira.end" and rest[-1]["payload"]["state"] == "done"
                snap = await (await cli.get(f"/api/ira/turns/{tid}?snapshot=1")).json()
                assert snap["state"] == "done" and no_ack(snap["text"]).startswith("word0")
                print("PASS  reconnect replays from the cursor with no gaps or repeats")

                # 6. Cancel mid-answer: ends once as cancelled, keeps what was said, mood resets.
                r = await cli.post("/api/ira/turns", json={"text": "SLOWTEST another story"})
                tid = r.headers["X-Ira-Turn"]
                got = await read_sse(r, stop_after=8)
                t0 = time.perf_counter()
                c = await cli.post(f"/api/ira/turns/{tid}/cancel", json={"reason": "barge_in"})
                assert c.status == 200
                tail = await read_sse(r)
                ends = [e for e in got + tail if e["type"] == "ira.end"]
                assert len(ends) == 1 and ends[0]["payload"]["state"] == "cancelled", ends
                assert time.perf_counter() - t0 < 1.0
                said = [x for x in hub.ira.chat if x.get("stopped")]
                assert said and no_ack(said[-1]["text"]).startswith("word0"), hub.ira.chat[-1]
                assert hub.ira.state_mood == "idle"
                print("PASS  cancel ends the turn once, keeps the spoken part, frees the mood")

                # 7. A new turn supersedes a live one (barge-in by speaking again).
                r1 = await cli.post("/api/ira/turns", json={"text": "SLOWTEST long one"})
                await read_sse(r1, stop_after=3)
                r2 = await cli.post("/api/ira/turns", json={"text": "hey there"})
                evs2 = await read_sse(r2)
                tail1 = await read_sse(r1)
                assert tail1[-1]["payload"]["state"] == "cancelled" and evs2[-1]["payload"]["state"] == "done"
                print("PASS  speaking again supersedes the live turn")

                # 8. Retried start with the same request_id returns the same turn (no duplicate work).
                n_calls = len(SEEN)
                body = {"text": "hello again", "request_id": "rq_same", "stream": False}
                a = await (await cli.post("/api/ira/turns", json=body)).json()
                b = await (await cli.post("/api/ira/turns", json=body)).json()
                assert a["turn_id"] == b["turn_id"]
                await asyncio.sleep(0.6)
                assert len(SEEN) == n_calls + 1, "a retried start must not call the model twice"
                bad = await cli.post("/api/ira/turns", json={"text": "different", "request_id": "rq_same"})
                assert bad.status == 409
                print("PASS  request_id dedupe and conflict")

                # 9. The legacy one-shot chat endpoint is unchanged.
                r = await cli.post("/api/ira/chat", json={"text": "hey, how are you?"})
                out = await r.json()
                assert r.status == 200 and out["ok"] and "Hello" in out["message"]["text"], out
                print("PASS  legacy /api/ira/chat still answers in one shot")


def test_safe_text_random_partitions() -> None:
    rnd = random.Random(11)
    samples = [
        "Hi <think>secret one</think>there <b>bold</b> a<b and 3 < 4.",
        "Answer: <tool_call>{\"name\": \"x\"}</tool_call>done <function=web_scout><parameter=q>x</parameter></function> ok",
        "<thinking>hidden</thinking>Shown <|im_start|>sys<|im_end|> end",
        "Nothing hidden here, just text with a < sign and </ odd bits",
    ]
    expect = [
        "Hi there <b>bold</b> a<b and 3 < 4.",
        "Answer: done  ok",
        "Shown  end",
        "Nothing hidden here, just text with a < sign and </ odd bits",
    ]
    for raw, want in zip(samples, expect):
        for _ in range(500):
            cuts = sorted(rnd.sample(range(1, len(raw)), min(len(raw) - 1, rnd.randint(1, 12))))
            st = SafeText()
            got = "".join(st.feed(raw[a:b]) for a, b in zip([0, *cuts], [*cuts, len(raw)])) + st.flush()
            assert got == want, (raw, cuts, got)


def test_lanes() -> None:
    fast = ["hey", "hi, how are you?", "thanks!", "explain transformers simply", "what is entropy", "I feel stuck"]
    agent = ["what's on my calendar tomorrow", "remind me at 5", "search the best laptop under 60k",
             "remember I like INR", "how is my research run doing", "explain this repo https://github.com/x/y",
             "send mom an email", "what's the weather now", "book a table", "check the price of rtx 5090",
             "open loops?", "summarize my inbox"]
    for t in fast:
        assert choose_lane(t) == "fast", t
    for t in agent:
        assert choose_lane(t) == "agent", t


def test_ack_echo_guard() -> None:
    """After "On it.", a lead-in that only acknowledges again is dropped; real first sentences are kept."""
    from sabha.ira_turns import Turn
    rnd = random.Random(5)
    cases = [
        ("Let me check. You prefer INR.", "You prefer INR."),
        ("Okay, let me look that up. Found it.", "Found it."),
        ("Sure! One sec. Here.", "One sec. Here."),          # only the first sentence is a candidate
        ("Got it, checking now... The run is at 40%.", "The run is at 40%."),
        ("Your flight is at 6.", "Your flight is at 6."),
        ("Let me tell you a story about a fox who could not sleep.", "Let me tell you a story about a fox who could not sleep."),
        ("word0 word1 word2", "word0 word1 word2"),
        ("Checking.", ""),
        ("Sure, your flight is at 6.", "Sure, your flight is at 6."),   # a fact after the lead-in is kept
        ("Okay, I cannot access Gmail.", "Okay, I cannot access Gmail."),
        ("Checking account: $40.", "Checking account: $40."),
        ("[focused] Let me check. You prefer INR.", "[focused] You prefer INR."),  # the acting tag stays
    ]

    async def run() -> None:
        for raw, want in cases:
            for _ in range(60):
                t = Turn("t", text="x", source="text")
                t.acknowledge("On it.")
                cuts = sorted(rnd.sample(range(1, len(raw)), min(len(raw) - 1, rnd.randint(1, 6))))
                for a, b in zip([0, *cuts], [*cuts, len(raw)]):
                    t.publish(raw[a:b])
                t.end_hop()
                got = t.answer_text()
                assert got == ("On it. " + want).strip(), (raw, cuts, got)
        # an empty first hop (straight to a tool) keeps the guard for the next one
        t = Turn("t", text="x", source="text")
        t.acknowledge("On it.")
        t.end_hop()
        t.step("web_search", "searching")
        t.publish("Let me check. Found it.")
        t.end_hop()
        assert t.answer_text() == "On it. Found it.", t.answer_text()
        # an unpunctuated lead-in right before a tool call is still recognised
        t = Turn("t", text="x", source="text")
        t.acknowledge("On it.")
        t.publish("Let me check")
        t.step("web_search", "searching")
        t.publish("Found it.")
        t.end_hop()
        assert t.answer_text() == "On it. Found it.", t.answer_text()
        assert t.model_text() == "Found it.", t.model_text()
    asyncio.run(run())


def test_live_turns() -> None:
    asyncio.run(scenario())


if __name__ == "__main__":
    test_safe_text_random_partitions()
    print("PASS  SafeText across 2000 random partitions")
    test_lanes()
    print("PASS  lane routing")
    test_ack_echo_guard()
    print("PASS  acknowledgement echo guard across random splits")
    test_live_turns()
    print("ALL TURN TESTS PASSED")
