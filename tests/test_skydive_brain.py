"""sabha/skydive/brain.py: the task loop against a scripted model and fake hands (no GPU, no browser)."""

import asyncio
import json
import time

import pytest

from sabha.skydive import brain as B

OBS = {"obs_id": "o_1", "tab": "T1", "url": "https://example.com/", "title": "Example",
       "viewport": {"w": 1000, "h": 500, "dpr": 1, "scroll_x": 0, "scroll_y": 0, "doc_h": 500},
       "shot": {"mime": "image/jpeg", "b64": "AAAA", "w": 1000, "h": 500},
       "elements": [{"id": 1, "role": "button", "name": "Go", "tag": "button", "box": [90, 40, 20, 20]}],
       "tabs": [{"id": "T1", "url": "https://example.com/", "title": "Example", "active": True}],
       "dialog": None, "frames": {"cross_origin": 0}}

DONE = {"status": "done", "detail": "ok", "changed": {"url": False, "title": False, "dom": True, "pixels": True,
                                                      "new_tab": None, "dialog": False}, "error": ""}
NOCHANGE = {"status": "done", "detail": "ok", "changed": {}, "error": ""}


def call(name, **args):
    return {"name": name, "arguments": json.dumps(args)}


class FakeModel:
    def __init__(self, script):
        self.script = list(script)
        self.seen = []
        self.base_url, self.model, self.think = "fake", "fake", "on"

    async def chat(self, messages, tools):
        await asyncio.sleep(0.002)  # a real model call yields to the loop; so must the fake
        self.seen.append(messages)
        check_tool_pairs(messages)
        step = self.script.pop(0) if self.script else [call("answer", content="out of script")]
        if isinstance(step, Exception):
            raise step
        calls = [dict(c, id=f"c{len(self.seen)}_{i}") for i, c in enumerate(step)]
        return B.Reply(content="thinking aloud", reasoning="", tool_calls=calls, usage={}, seconds=0.01)


def check_tool_pairs(messages):
    """Every assistant tool call is answered by a tool message before the next assistant/user turn."""
    pending = set()
    for m in messages:
        if m["role"] == "assistant":
            assert not pending, f"unanswered tool calls {pending}"
            pending = {c["id"] for c in m.get("tool_calls") or []}
        elif m["role"] == "tool":
            pending.discard(m["tool_call_id"])
        elif m["role"] == "user" and pending:
            raise AssertionError(f"user turn before tool results for {pending}")


class FakeHands:
    def __init__(self, results=None, obs=None, grant=None):
        self.connected = True
        self.results = list(results or [])
        self.acts = []
        self.obs_ids = []
        self.obs = obs or OBS
        self.notes = []
        self.observes = 0
        self.grant = grant or {"granted": True, "reason": ""}
        self.started, self.ended, self.stops = [], [], []
        self.chains, self.observe_asks = [], []
        self.look_in_result = False
        self.observes_in_result = 0

    async def start_task(self, task, timeout=900):
        await asyncio.sleep(0.001)
        self.started.append(task)
        return self.grant

    async def end_task(self, task_id, state):
        self.ended.append((task_id, state))

    async def stop(self, task_id):
        self.stops.append(task_id)

    async def observe(self, task_id, tab=None, shot=True, max_elems=150, timeout=20):
        self.observes += 1
        if not self.connected:
            raise B.HandsGone("gone")
        obs = json.loads(json.dumps(self.obs))
        obs["obs_id"] = f"o_{self.observes}"
        return obs

    async def act(self, task_id, obs_id, action, why="", timeout=30, chain=0, observe=None):
        await asyncio.sleep(0.002)
        self.acts.append(action)
        self.obs_ids.append(obs_id)
        self.chains.append(chain)
        self.observe_asks.append(bool(observe))
        res = dict(self.results.pop(0) if self.results else DONE)
        if observe and self.look_in_result:
            self.observes_in_result += 1
            obs = json.loads(json.dumps(self.obs))
            obs["obs_id"] = f"r_{self.observes_in_result}"
            res["obs"] = obs
        return res

    async def notify(self, t, body):
        self.notes.append((t, body))


async def run(script, hands=None, setup=None, until=("done", "failed", "stopped")):
    events = []
    model = FakeModel(script)
    mgr = B.SkydiveManager(lambda t, d: events.append((t, d)), model=model)
    mgr.set_hands(hands or FakeHands())
    task = mgr.submit("click Go then tell me")
    if setup:
        await setup(mgr, task)
    for _ in range(400):
        if task.state in until:
            break
        await asyncio.sleep(0.01)
    await mgr.close()
    return task, mgr, model, events


def test_click_then_answer():
    hands = FakeHands()
    task, mgr, model, events = asyncio.run(run([[call("click", element="Go", x=100, y=100, id=1)],
                                                [call("answer", content="clicked")]], hands))
    assert task.state == "done" and task.answer == "clicked" and task.actions == 1
    assert hands.acts == [{"kind": "click", "id": 1, "x": 100, "y": 50, "element": "Go", "button": "left", "clicks": 1}]
    assert hands.obs_ids == ["o_1"] and hands.started[0]["text"] == "click Go then tell me"
    tool_msgs = [m for m in model.seen[1] if m["role"] == "tool"]
    assert tool_msgs[0]["content"].startswith("Done: ok. Changed: dom, pixels")
    kinds = [e[0] for e in events]
    assert "skydive.step" in kinds and "skydive.action" in kinds and kinds[-1] == "skydive.task"


def test_answer_right_after_acting_needs_a_fresh_look():
    hands = FakeHands()
    task, _, model, _ = asyncio.run(run([[call("click", element="Go", x=1, y=1), call("answer", content="too soon")],
                                         [call("answer", content="now")]], hands))
    assert task.state == "done" and task.answer == "now"
    refused = [m["content"] for m in model.seen[1] if m["role"] == "tool"]
    assert any(c.startswith("Not accepted yet") for c in refused)  # the answer never counts in the same turn as an act


def test_invalid_call_is_explained_to_the_model():
    task, _, model, _ = asyncio.run(run([[call("click", element="x", x=5000, y=1)], [call("answer", content="ok")]]))
    assert task.state == "done"
    assert any("invalid call" in m["content"] and "between 0 and 1000" in m["content"]
               for m in model.seen[1] if m["role"] == "tool")


def test_chain_max_one_keeps_one_action_per_observation():
    async def one(mgr, task):
        mgr.chain_max = 1

    hands = FakeHands()
    task, _, model, _ = asyncio.run(run([[call("click", element="a", x=1, y=1), call("type", text="hi")],
                                         [call("answer", content="ok")]], hands, setup=one))
    assert len(hands.acts) == 1 and task.state == "done"
    assert any(m["content"].startswith("Skipped") for m in model.seen[1] if m["role"] == "tool")


def test_chain_runs_several_actions_on_one_observation():
    hands = FakeHands()
    task, _, model, _ = asyncio.run(run([[call("click", element="a", x=1, y=1), call("type", text="hi"),
                                          call("press", keys="Enter")],
                                         [call("answer", content="ok")]], hands))
    assert task.state == "done" and len(hands.acts) == 3
    assert hands.obs_ids == ["o_1"] * 3 and hands.chains == [0, 1, 2]
    assert hands.observe_asks == [False, False, True]  # only the last act asks for the look in its result
    check_tool_pairs(model.seen[1])


def test_chain_stops_when_the_address_changes():
    moved = {**DONE, "changed": {**DONE["changed"], "url": True}}
    hands = FakeHands(results=[moved])
    task, _, model, _ = asyncio.run(run([[call("click", element="a", x=1, y=1), call("type", text="hi"),
                                          call("press", keys="Enter")],
                                         [call("answer", content="ok")]], hands))
    assert task.state == "done" and len(hands.acts) == 1
    skipped = [m["content"] for m in model.seen[1] if m["role"] == "tool" and m["content"].startswith("Skipped")]
    assert len(skipped) == 2


def test_older_hands_without_chains_fall_back_to_one_act_per_look():
    stale = {"status": "failed", "detail": "stale observation", "changed": {}, "error": "stale observation"}
    hands = FakeHands(results=[DONE, stale])
    task, mgr, model, _ = asyncio.run(run([[call("click", element="a", x=1, y=1), call("type", text="hi")],
                                           [call("click", element="a", x=1, y=1), call("type", text="hi")],
                                           [call("answer", content="ok")]], hands))
    assert task.state == "done"
    assert hands.chains == [0, 1, 0]  # after the refusal, the next reply runs one act only
    assert mgr._chains_ok is False and task.actions == 2


def test_look_inside_the_result_saves_an_observe():
    hands = FakeHands()
    hands.look_in_result = True
    task, _, _, events = asyncio.run(run([[call("click", element="a", x=1, y=1)],
                                          [call("click", element="a", x=2, y=2)],
                                          [call("answer", content="ok")]], hands))
    assert task.state == "done"
    assert hands.observes == 1 and hands.observes_in_result == 2  # one observe, then each result carried the look
    assert hands.obs_ids == ["o_1", "r_1"]
    steps = [d for t, d in events if t == "skydive.step"]
    assert [s["clocks"]["obs_src"] for s in steps] == ["observe", "result", "result"]
    assert all("ttft_ms" in s["clocks"] for s in steps)


def test_refused_grant_fails_the_task_without_acting():
    hands = FakeHands(grant={"granted": False, "reason": "you declined it in the console"})
    task, _, _, _ = asyncio.run(run([[call("click", element="a", x=1, y=1)]], hands))
    assert task.state == "failed" and "declined" in task.error and hands.acts == [] and hands.observes == 0


def test_lost_result_is_reported_as_uncertain():
    class Flaky(FakeHands):
        async def act(self, task_id, obs_id, action, why="", timeout=30, chain=0, observe=None):
            self.acts.append(action)
            raise B.HandsGone("socket closed")

    hands = Flaky()
    task, _, model, _ = asyncio.run(run([[call("click", element="a", x=1, y=1)], [call("answer", content="ok")]], hands))
    assert task.state == "done" and len(hands.acts) == 1  # never retried by itself
    assert any("may or may not have happened" in m["content"] for m in model.seen[1] if m["role"] == "tool")


def test_correction_during_inference_discards_the_reply():
    class Slow(FakeModel):
        async def chat(self, messages, tools):
            if len(self.seen) == 0:
                await asyncio.sleep(0.15)  # the user types a correction meanwhile
            return await super().chat(messages, tools)

    async def correct(mgr, task):
        for _ in range(100):
            if task.steps >= 1:
                break
            await asyncio.sleep(0.005)
        mgr.message(task.id, "no, use the other site")

    async def main():
        hands = FakeHands()
        model = Slow([[call("click", element="stale", x=1, y=1)], [call("answer", content="ok")]])
        mgr = B.SkydiveManager(lambda t, d: None, model=model)
        mgr.set_hands(hands)
        task = mgr.submit("open the site")
        await correct(mgr, task)
        for _ in range(300):
            if task.state == "done":
                break
            await asyncio.sleep(0.01)
        await mgr.close()
        return task, hands, model

    task, hands, model = asyncio.run(main())
    assert task.state == "done" and hands.acts == []  # the stale click was never sent
    assert any("no, use the other site" in str(m.get("content")) for m in model.seen[-1] if m["role"] == "user")


def test_no_tool_calls_fails_after_nudges():
    task, _, model, _ = asyncio.run(run([[]] * 10))
    assert task.state == "failed" and "stopped calling tools" in task.error
    assert any(m["role"] == "user" and "Call a tool" in str(m["content"]) for m in model.seen[-1])


def test_repeating_without_change_fails():
    hands = FakeHands(results=[NOCHANGE] * 10)
    task, _, _, _ = asyncio.run(run([[call("press", keys="Enter")]] * 10, hands))
    assert task.state == "failed" and "repeating" in task.error
    assert len(hands.acts) == B.REPEAT_FAIL - 1


def test_repeating_with_progress_is_fine():
    hands = FakeHands()  # every scroll changes the screen
    task, _, _, _ = asyncio.run(run([[call("scroll", direction="down")]] * 7 + [[call("answer", content="read it")]], hands))
    assert task.state == "done" and len(hands.acts) == 7


def test_ask_user_waits_for_a_message():
    async def answer_later(mgr, task):
        for _ in range(200):
            if task.state == "waiting_user":
                break
            await asyncio.sleep(0.01)
        assert task.question == "Which account?"
        mgr.message(task.id, "the work one")

    task, _, model, _ = asyncio.run(run([[call("ask_user", question="Which account?")], [call("answer", content="ok")]],
                                        setup=answer_later))
    assert task.state == "done"
    assert any(m["role"] == "tool" and "The user answered: the work one" in m["content"] for m in model.seen[1])


def test_interjection_reaches_the_model():
    async def interject(mgr, task):
        for _ in range(200):
            if task.state == "running":
                break
            await asyncio.sleep(0.005)
        mgr.message(None, "actually use the second button")

    script = [[call("wait", seconds=0.2)]] * 3 + [[call("answer", content="ok")]]
    task, _, model, _ = asyncio.run(run(script, setup=interject))
    assert task.state == "done"
    assert any("actually use the second button" in str(m.get("content")) for m in model.seen[-1] if m["role"] == "user")


def test_stop_from_the_laptop_stops_the_task():
    hands = FakeHands(results=[{"status": "stopped", "detail": "STOP is on", "changed": {}, "error": ""}])
    task, _, _, _ = asyncio.run(run([[call("click", element="a", x=1, y=1)]] * 3, hands))
    assert task.state == "stopped"


def test_stop_from_the_ui_cancels_a_running_task():
    async def stop_it(mgr, task):
        for _ in range(200):
            if task.steps >= 2:
                break
            await asyncio.sleep(0.005)
        mgr.stop(task.id)

    task, _, _, _ = asyncio.run(run([[call("wait", seconds=0.2)]] * 50, setup=stop_it))
    assert task.state == "stopped"


def test_laptop_not_connected_fails_cleanly():
    hands = FakeHands()
    hands.connected = False

    async def short(mgr, task):
        mgr.hands_wait_s = 0.05

    task, _, _, _ = asyncio.run(run([[call("answer", content="x")]], hands, setup=short))
    assert task.state == "failed" and "not connected" in task.error


def test_model_error_fails_the_task():
    task, _, _, _ = asyncio.run(run([B.ModelError("model server unreachable")]))
    assert task.state == "failed" and "unreachable" in task.error


def test_queue_runs_tasks_one_after_another():
    async def main():
        model = FakeModel([[call("answer", content="one")], [call("answer", content="two")]])
        mgr = B.SkydiveManager(lambda t, d: None, model=model)
        mgr.set_hands(FakeHands())
        t1, t2 = mgr.submit("first"), mgr.submit("second")
        for _ in range(300):
            if t2.state == "done":
                break
            await asyncio.sleep(0.01)
        await mgr.close()
        return t1, t2

    t1, t2 = asyncio.run(main())
    assert (t1.state, t1.answer, t2.state, t2.answer) == ("done", "one", "done", "two")
    assert t1.ended <= t2.started


def test_submit_validation():
    mgr = B.SkydiveManager(lambda t, d: None, model=FakeModel([]))
    with pytest.raises(ValueError):
        mgr.submit("   ")
    with pytest.raises(ValueError):
        mgr.submit("x" * 5000)


def test_result_text():
    assert B.result_text(DONE) == "Done: ok. Changed: dom, pixels"
    assert B.result_text(NOCHANGE) == "Done: ok. Changed: nothing visible"
    assert B.result_text({"status": "denied", "detail": "click 'Send'"}).startswith("The user did not approve")
    assert B.result_text({"status": "blocked", "detail": "file: is not allowed"}).startswith("Blocked by the safety rules")


class HealthModel(FakeModel):
    """A scripted model whose server reports a health state per check (the last one repeats)."""

    def __init__(self, script, health):
        super().__init__(script)
        self.health_script = list(health)
        self.checks = 0

    async def health(self):
        self.checks += 1
        return self.health_script.pop(0) if len(self.health_script) > 1 else self.health_script[0]


async def run_with(model, hands=None, wait_s=None, until=("done", "failed", "stopped")):
    events = []
    mgr = B.SkydiveManager(lambda t, d: events.append((t, json.loads(json.dumps(d)))), model=model)
    if wait_s is not None:
        mgr.model_wait_s = wait_s
    mgr.set_hands(hands or FakeHands())
    task = mgr.submit("click Go then tell me")
    deadline = time.monotonic() + 10  # by the clock: on Windows a sleep under ~16 ms returns at once
    while task.state not in until and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    await mgr.close()
    return task, mgr, events


def test_a_task_sent_while_the_model_loads_waits_for_it(monkeypatch):
    monkeypatch.setattr(B, "MODEL_POLL_S", 0.02)
    hands = FakeHands()
    model = HealthModel([[call("answer", content="ok")]], ["loading", "loading", "loading", "ready"])
    task, mgr, events = asyncio.run(run_with(model, hands))
    assert task.state == "done" and task.answer == "ok"
    assert [d["state"] for t, d in events if t == "skydive.model"][:2] == ["loading", "ready"]
    waiting = [d for t, d in events if t == "skydive.task" and d.get("question", "").startswith("Waiting for the model")]
    assert waiting and waiting[0]["state"] == "running"
    assert hands.started, "the laptop is asked only after the model is up"
    assert ("model", {"state": "ready"}) in hands.notes  # the laptop hears the model's state
    assert mgr.state()["model"]["state"] == "ready"


def test_a_model_that_never_loads_fails_the_task_without_asking_the_laptop(monkeypatch):
    monkeypatch.setattr(B, "MODEL_POLL_S", 0.02)
    hands = FakeHands()
    task, _, _ = asyncio.run(run_with(HealthModel([], ["loading"]), hands, wait_s=0.1))
    assert task.state == "failed" and "did not come up" in task.error
    assert hands.started == [] and hands.observes == 0


def test_a_model_restart_mid_task_waits_then_looks_again(monkeypatch):
    monkeypatch.setattr(B, "MODEL_POLL_S", 0.02)
    hands = FakeHands()
    script = [[call("click", element="Go", x=100, y=100, id=1)], B.ModelError("model server unreachable"),
              [call("answer", content="done after restart")]]
    # ready (start), ready (first step), then down/loading after the error, then ready again
    model = HealthModel(script, ["ready", "ready", "down", "loading", "ready"])
    task, _, _ = asyncio.run(run_with(model, hands))
    assert task.state == "done" and task.answer == "done after restart"
    assert hands.observes == 3  # the look before the failed call is thrown away and taken again
    last = model.seen[-1]
    assert sum(1 for m in last if m["role"] == "tool") == 1 and check_tool_pairs(last) is None


def test_model_errors_while_the_server_is_up_still_fail():
    task, _, _ = asyncio.run(run_with(HealthModel([B.ModelError("HTTP 400: bad request")], ["ready"])))
    assert task.state == "failed" and "bad request" in task.error


def test_stop_while_waiting_for_the_model(monkeypatch):
    monkeypatch.setattr(B, "MODEL_POLL_S", 0.02)

    async def main():
        mgr = B.SkydiveManager(lambda t, d: None, model=HealthModel([], ["loading"]))
        mgr.set_hands(FakeHands())
        task = mgr.submit("anything")
        await asyncio.sleep(0.3)
        assert task.state == "running" and task.question.startswith("Waiting for the model")
        mgr.stop(task.id)
        deadline = time.monotonic() + 5
        while task.state != "stopped" and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await mgr.close()
        return task

    task = asyncio.run(main())
    assert task.state == "stopped" and task.error == "stopped by the user"


# ---- line format (docs/SKYDIVE.md 4.1) and the streamed reply (3.5) ----------------------------------------

class LinesModel(FakeModel):
    """A scripted model that writes command lines (as content) instead of tool calls."""

    async def chat(self, messages, tools):
        await asyncio.sleep(0.002)
        self.seen.append(messages)
        assert not tools, "the line format sends no tool schemas"
        step = self.script.pop(0) if self.script else 'answer "out of script"'
        return B.Reply(content=step, reasoning="", tool_calls=[], usage={}, seconds=0.01)


async def run_lines(script, hands=None):
    events = []
    model = LinesModel(script)
    mgr = B.SkydiveManager(lambda t, d: events.append((t, d)), model=model)
    mgr.wire = "lines"
    mgr.set_hands(hands or FakeHands())
    task = mgr.submit("search for skydive")
    for _ in range(400):
        if task.state in ("done", "failed", "stopped"):
            break
        await asyncio.sleep(0.01)
    await mgr.close()
    return task, mgr, model, events


def test_lines_run_in_order_and_are_reported():
    hands = FakeHands()
    task, _, model, _ = asyncio.run(run_lines(['```\nclick #1\ntype #1 "skydive" submit\n```',
                                               'answer "searched"'], hands))
    assert task.state == "done" and task.answer == "searched"
    assert [a["kind"] for a in hands.acts] == ["click", "type"]
    assert hands.acts[0]["id"] == 1 and (hands.acts[0]["x"], hands.acts[0]["y"]) == (100, 50)  # #1 centre, CSS px
    assert hands.acts[1]["submit"] is True and hands.chains == [0, 1]
    system = model.seen[0][0]["content"]
    assert "one per line" in system and "click #N" in system
    results = [m for m in model.seen[1] if m["role"] == "user" and "What your lines did" in str(m["content"])]
    assert results and "1. `click #1`: Done" in results[0]["content"]


def test_a_bad_line_stops_the_rest_of_the_reply():
    hands = FakeHands()
    task, _, model, _ = asyncio.run(run_lines(['click #1\nclick 5000 5\ntype "x"', 'answer "ok"'], hands))
    assert task.state == "done" and len(hands.acts) == 1
    text = next(m["content"] for m in model.seen[1] if m["role"] == "user" and "What your lines did" in str(m["content"]))
    assert "invalid call" in text and "Skipped" in text


def test_prose_only_reply_is_nudged():
    task, _, model, _ = asyncio.run(run_lines(["I think I should click the button.", 'answer "ok"']))
    assert task.state == "done"
    assert any("no command lines" in str(m.get("content")) for m in model.seen[1] if m["role"] == "user")


def test_stream_yields_each_tool_call_as_soon_as_the_next_starts():
    """ModelClient.stream against a real SSE server: the first call comes before the reply ends."""
    from aiohttp import web

    chunks = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "click", "arguments": '{"x":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '1,"y":2,"element":"a"}'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "b", "function": {"name": "press", "arguments": '{"keys":"Enter"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "timings": {"cache_n": 7, "prompt_ms": 12.5}},
    ]
    gate = asyncio.Event()

    async def handler(request):
        body = await request.json()
        assert body["stream"] is True and body["parallel_tool_calls"] is True
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for i, c in enumerate(chunks):
            if i == 3:
                await gate.wait()  # the reply does not end until the test has seen the first call
            await resp.write(f"data: {json.dumps(c)}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    async def main():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        m = B.ModelClient(base_url=f"http://127.0.0.1:{port}/v1", model="t", think="off")
        seen = []
        try:
            async for ev in m.stream([{"role": "user", "content": "go"}], [{"type": "function"}]):
                seen.append(ev)
                if ev.kind == "call" and ev.call["name"] == "click":
                    assert not gate.is_set()
                    gate.set()
        finally:
            await m.aclose()
            await runner.cleanup()
        return seen

    seen = asyncio.run(main())
    calls = [e.call for e in seen if e.kind == "call"]
    assert [c["name"] for c in calls] == ["click", "press"]
    assert json.loads(calls[0]["arguments"]) == {"x": 1, "y": 2, "element": "a"}
    end = seen[-1]
    assert end.kind == "end" and end.finish == "tool_calls" and end.timings["cache_n"] == 7
