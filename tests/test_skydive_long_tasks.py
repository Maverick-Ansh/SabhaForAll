"""Long tasks: 150 actions and 90 minutes, old steps folded so the history fits the model's context, a last answer
at the action limit, and smaller scrolls (sabha/skydive/brain.py, prompt.py, actions.py)."""

import asyncio
import json
import time

from sabha.skydive import actions as A
from sabha.skydive import brain as B
from sabha.skydive import prompt as P
from test_skydive_brain import DONE, OBS, FakeHands, FakeModel, call, check_tool_pairs


async def _run(model, hands, deadline_s=60.0):
    events = []
    mgr = B.SkydiveManager(lambda t, d: events.append((t, d)), model=model)
    mgr.set_hands(hands)
    task = mgr.submit("a long job")
    deadline = time.monotonic() + deadline_s  # by the clock: on Windows a sleep under ~16 ms returns at once
    while task.state not in ("done", "failed", "stopped") and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    await mgr.close()
    return task


def _text(messages):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, list):
            out.extend(str(p.get("text") or "") for p in c)
        for tc in m.get("tool_calls") or []:
            out.append(json.dumps(tc))
    return "\n".join(out)


def _history(n_turns, *, correction_after=None, answer_in=None):
    history = [{"role": "system", "content": P.SYSTEM_PROMPT}, P.task_message("do the long thing")]
    for i in range(1, n_turns + 1):
        obs = dict(OBS, title=f"Page {i}", url=f"https://example.com/{i}")
        history.append(P.observation_message(obs))
        history.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "click", "arguments": json.dumps({"id": 1})}}]})
        result = "The user answered: blue, the second one" if i == answer_in else f"Done: clicked step {i}. Changed: dom"
        history.append({"role": "tool", "tool_call_id": f"c{i}", "content": result})
        if i == correction_after:
            history.append(P.user_interjection("use the blue one instead"))
    return history


def test_a_150_action_task_runs_with_a_folded_history_and_answers_at_the_limit():
    assert B.MAX_ACTIONS == 150 and B.MAX_TASK_S == 90 * 60
    script = [[call("click", element="Go", x=100 + (i % 7), y=100, id=1)] for i in range(150)]
    script.append([call("answer", content="all done")])
    model, hands = FakeModel(script), FakeHands()
    task = asyncio.run(_run(model, hands))
    assert task.state == "done" and task.answer == "all done" and task.actions == 150 and len(hands.acts) == 150
    last = model.seen[-1]
    check_tool_pairs(last)
    folded = [m for m in last if str(m.get("content") or "").startswith(P.FOLDED_HEADER)]
    assert len(folded) == 1 and "- step 1: on \"Example\"" in folded[0]["content"]
    whole = sum(1 for m in last if isinstance(m.get("content"), list) and m["content"][0].get("text") == "<observation>\n")
    assert P.KEEP_TURNS <= whole <= 2 * P.KEEP_TURNS - 1
    assert len(_text(last)) < 120_000  # about 30k characters of receipts plus the newest steps: well inside 32k tokens
    assert "You have used all 150 actions" in _text(last)


def test_an_action_after_the_limit_is_refused_and_the_task_fails(monkeypatch):
    monkeypatch.setattr(B, "MAX_ACTIONS", 3)
    script = [[call("click", element="Go", x=100 + i, y=100, id=1)] for i in range(5)]
    hands = FakeHands()
    task = asyncio.run(_run(FakeModel(script), hands))
    assert task.state == "failed" and "3 actions" in (task.error or "") and len(hands.acts) == 3


def test_the_time_limit_starts_at_the_grant(monkeypatch):
    monkeypatch.setattr(B, "MAX_TASK_S", 0.5)

    class SlowGrant(FakeHands):
        async def start_task(self, task, timeout=900):
            await asyncio.sleep(0.8)  # the person took a while to accept on the laptop
            return await super().start_task(task, timeout)

    task = asyncio.run(_run(FakeModel([[call("answer", content="quick")]]), SlowGrant()))
    assert task.state == "done" and task.answer == "quick"


def test_folding_keeps_corrections_and_answers_word_for_word():
    out = P.trim(_history(25, correction_after=2, answer_in=3))
    check_tool_pairs(out)
    folded = next(m["content"] for m in out if str(m.get("content") or "").startswith(P.FOLDED_HEADER))
    assert "use the blue one instead" in folded and "The user answered: blue, the second one" in folded
    assert folded.index("- step 2:") < folded.index("use the blue one instead") < folded.index("- step 3:")
    assert out[0]["role"] == "system" and out[1]["content"].startswith("Task from the user")
    assert all(not k.startswith("_") for m in out for k in m)


def test_a_recent_correction_stays_a_message_of_its_own():
    out = P.trim(_history(25, correction_after=24))
    assert any(m["role"] == "user" and str(m["content"]).startswith("[user, ") for m in out)
    folded = next(m["content"] for m in out if str(m.get("content") or "").startswith(P.FOLDED_HEADER))
    assert "use the blue one instead" not in folded


def test_the_folded_prefix_changes_only_in_jumps():
    def folded(n):
        out = P.trim(_history(n))
        return next((m["content"] for m in out if str(m.get("content") or "").startswith(P.FOLDED_HEADER)), None)
    assert all(folded(n) is None for n in range(1, 20))
    assert len({folded(n) for n in range(20, 30)}) == 1  # the same cached prefix for ten steps
    assert folded(30) != folded(29) and folded(30).count("- step ") == 20


def test_short_histories_are_not_folded():
    h = _history(12)
    assert P.trim(h) == P.trim(h, keep_turns=0)  # under 2 x KEEP_TURNS steps nothing is folded


def test_a_big_scroll_is_cut_to_two_screens_not_refused():
    shot = A.Shot(w=1000, h=500, element_ids=frozenset(), tab_ids=frozenset())
    got = A.parse_call("scroll", json.dumps({"direction": "down", "amount": 5}), shot)
    assert got.kind == "act" and got.action["dy"] == 1000  # 2 screens of 500 px
    assert A.parse_call("scroll", json.dumps({"direction": "down", "amount": 0.1}), shot).kind == "error"
