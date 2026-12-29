"""The brain: one agent loop per task, on the box, talking to the model and to the hands (docs/SKYDIVE.md 7).

The hands are reached through a `Hands` object (the link socket in api.py, a fake in tests). The model is any
OpenAI-compatible endpoint; by default the llama-server running Holo4 on this box.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable, Protocol

import aiohttp

from . import actions as A
from . import prompt as P

log = logging.getLogger("sabha.skydive.brain")

MAX_ACTIONS = int(os.environ.get("SKYDIVE_MAX_ACTIONS", "150"))
MAX_TASK_S = float(os.environ.get("SKYDIVE_MAX_TASK_S", str(90 * 60)))  # counted from the laptop's grant
# Actions taken from one model reply, all planned on one observation (docs/SKYDIVE.md 3.5). 1 = one per look.
CHAIN_MAX = max(1, min(6, int(os.environ.get("SKYDIVE_CHAIN_MAX", "6"))))
MAX_CALLS_PER_REPLY = CHAIN_MAX
WIRE_FORMAT = os.environ.get("SKYDIVE_WIRE_FORMAT", "tools").strip().lower()  # tools | lines (docs/SKYDIVE.md 4.1)
CLOCKS_LOG = os.environ.get("SKYDIVE_CLOCKS_LOG", "")  # a JSONL file for the per-step clocks (empty: events only)
# Actions after which the next look is needed anyway: their act asks the hands for the observation in its result.
LOOK_AFTER = frozenset({"navigate", "new_tab", "back", "forward", "reload", "switch_tab", "close_tab", "dialog", "wait"})
MAX_NUDGES = 3  # replies without a tool call before the task fails
ACT_TIMEOUT_S = 30.0
OBSERVE_TIMEOUT_S = 20.0
ASK_TIMEOUT_S = 30 * 60.0
REPEAT_WARN, REPEAT_FAIL = 3, 5
GRANT_TIMEOUT_S = 15 * 60.0  # a task typed in the Sabha UI waits this long for you to accept it on the laptop
MODEL_WAIT_S = float(os.environ.get("SKYDIVE_MODEL_WAIT_S", str(20 * 60)))  # a task waits this long for a loading model
MODEL_POLL_S = 3.0  # how often the model's health is checked while it is not ready
MODEL_WATCH_S = 15.0  # and while it is
MODEL_RETRIES = 2  # model errors in one task that wait for the server to come back (then look again) before failing
SHOTS_KEPT = 30
LOG_KEPT = 300


class HandsGone(Exception):
    """The laptop is not connected (or dropped mid-request)."""


class Hands(Protocol):
    """The laptop as the brain sees it (api.HandsLink on the box, fakes in tests). docs/SKYDIVE.md 3.4."""

    connected: bool

    async def start_task(self, task: dict, timeout: float = GRANT_TIMEOUT_S) -> dict:
        """task.start -> the hands' task.grant body: {"granted": bool, "reason": str}."""
        ...

    async def end_task(self, task_id: str, state: str) -> None: ...

    async def observe(self, task_id: str, tab: str | None = None, shot: bool = True, max_elems: int = 150,
                      timeout: float = OBSERVE_TIMEOUT_S) -> dict: ...

    async def act(self, task_id: str, obs_id: str, action: dict, why: str = "", timeout: float = ACT_TIMEOUT_S,
                  chain: int = 0, observe: dict | None = None) -> dict:
        """One action; the link extends `timeout` while a person is being asked to approve it. `chain` and
        `observe` are the fast path of docs/SKYDIVE.md 3.5."""
        ...

    async def stop(self, task_id: str | None) -> None: ...

    async def notify(self, t: str, body: dict) -> None: ...


@dataclass
class Reply:
    content: str
    reasoning: str
    tool_calls: list[dict]
    usage: dict
    seconds: float


class ModelError(Exception):
    pass


@dataclass
class StreamEvent:
    """One piece of a streamed reply: text as it comes, a tool call once it is complete, then the end."""
    kind: str  # "content" | "reasoning" | "call" | "end"
    text: str = ""
    call: dict | None = None
    finish: str = ""
    usage: dict | None = None
    timings: dict | None = None


class ModelClient:
    """Chat completions with tools against an OpenAI-compatible server (llama-server, vLLM, any API)."""

    def __init__(self, base_url: str | None = None, model: str | None = None, api_key: str | None = None,
                 think: str | None = None, temperature: float | None = None, timeout_s: float = 180.0):
        self.base_url = (base_url or os.environ.get("SKYDIVE_MODEL_URL") or "http://127.0.0.1:8090/v1").rstrip("/")
        self.model = model or os.environ.get("SKYDIVE_MODEL_NAME") or "holo4"
        self.api_key = api_key if api_key is not None else os.environ.get("SKYDIVE_MODEL_KEY", "")
        self.think = (think or os.environ.get("SKYDIVE_THINK") or "on").lower()  # on | off
        self.temperature = temperature if temperature is not None else float(os.environ.get("SKYDIVE_TEMPERATURE", "0.8"))
        self.timeout_s = timeout_s
        self._required_ok = True  # flips off if the server rejects tool_choice "required"

    async def health(self, timeout: float = 4.0) -> str:
        """"ready", "loading" (llama-server answers 503 while it loads the weights) or "down" (nothing answers)."""
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.get(f"{root}/health", headers=headers) as r:
                    if r.status == 503:
                        return "loading"
                    return "down" if r.status >= 500 else "ready"  # a server without /health (404) is taken as ready
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, OSError):
            return "down"

    async def _session(self) -> aiohttp.ClientSession:
        sess = getattr(self, "_sess", None)
        if sess is None or sess.closed:
            # One pooled connection per box: no new TCP (and TLS) handshake for each step.
            sess = self._sess = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=4, keepalive_timeout=60))
        return sess

    async def aclose(self) -> None:
        sess = getattr(self, "_sess", None)
        if sess is not None and not sess.closed:
            await sess.close()

    async def stream(self, messages: list[dict], tools: list[dict] | None):
        """The reply as it is written (`stream: true`), as StreamEvents. A tool call is yielded the moment the next
        one starts (or the reply ends), so the brain can run it while the model writes the rest. Closing the
        generator early (the brain stops a reply whose plan broke) closes the HTTP stream, which makes
        llama-server stop generating and free its slot."""
        body = {"model": self.model, "messages": messages, "temperature": self.temperature, "max_tokens": 3072,
                "stream": True, "stream_options": {"include_usage": True},
                "chat_template_kwargs": {"enable_thinking": self.think != "off"}}
        if tools:
            body.update(tools=tools, parallel_tool_calls=True, tool_choice="required" if self._required_ok else "auto")
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        sess = await self._session()
        timeout = aiohttp.ClientTimeout(total=self.timeout_s, sock_read=self.timeout_s)
        resp = None
        last_err = ""
        for attempt in range(3):
            try:
                resp = await sess.post(f"{self.base_url}/chat/completions", json=body, headers=headers, timeout=timeout)
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as e:
                resp = None
                last_err = f"{type(e).__name__}: {e}"
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if resp.status == 200:
                break
            status, text = resp.status, await resp.text()
            resp.release()
            resp = None
            if status == 400 and tools and self._required_ok and "tool_choice" in text:
                self._required_ok = False
                body["tool_choice"] = "auto"
                continue
            if status >= 500 or status == 429:
                last_err = f"HTTP {status}: {text[:300]}"
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            raise ModelError(f"model server said HTTP {status}: {text[:500]}")
        if resp is None:
            raise ModelError(f"model server unreachable at {self.base_url} ({last_err})")
        calls: dict[int, dict] = {}
        sent: set[int] = set()
        finish, usage, timings = "", None, None

        def done_call(i: int) -> StreamEvent:
            sent.add(i)
            c = calls[i]
            return StreamEvent("call", call={"id": c["id"] or f"call_{i}", "name": c["name"], "arguments": c["arguments"] or "{}"})

        try:
            async for raw in resp.content:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    doc = json.loads(data)
                except ValueError:
                    continue
                if doc.get("error"):
                    raise ModelError(f"model server error mid-reply: {str(doc['error'])[:300]}")
                usage = doc.get("usage") or usage
                timings = doc.get("timings") or timings
                for ch in doc.get("choices") or []:
                    delta = ch.get("delta") or {}
                    think = delta.get("reasoning_content") or delta.get("reasoning")
                    if think:
                        yield StreamEvent("reasoning", text=think)
                    if delta.get("content"):
                        yield StreamEvent("content", text=delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        i = int(tc.get("index", len(calls)))
                        for j in sorted(k for k in calls if k < i and k not in sent):
                            yield done_call(j)  # a new call started: the ones before it are complete
                        c = calls.setdefault(i, {"id": "", "name": "", "arguments": ""})
                        c["id"] = c["id"] or tc.get("id") or ""
                        fn = tc.get("function") or {}
                        if fn.get("name") and not c["name"]:
                            c["name"] = fn["name"]
                        args = fn.get("arguments")
                        if args:
                            c["arguments"] += args if isinstance(args, str) else json.dumps(args)
                    if ch.get("finish_reason"):
                        finish = ch["finish_reason"]
            for j in sorted(k for k in calls if k not in sent):
                yield done_call(j)
            yield StreamEvent("end", finish=finish, usage=usage or {}, timings=timings or {})
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as e:
            raise ModelError(f"the model stream broke: {type(e).__name__}: {e}") from None
        finally:
            resp.close()

    async def chat(self, messages: list[dict], tools: list[dict]) -> Reply:
        body = {"model": self.model, "messages": messages, "tools": tools, "parallel_tool_calls": False,
                "tool_choice": "required" if self._required_ok else "auto",
                "temperature": self.temperature, "max_tokens": 3072, "stream": False,
                "chat_template_kwargs": {"enable_thinking": self.think != "off"}}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        t0 = time.monotonic()
        last_err = ""
        for attempt in range(3):
            try:
                timeout = aiohttp.ClientTimeout(total=self.timeout_s)
                async with aiohttp.ClientSession(timeout=timeout) as s:
                    async with s.post(f"{self.base_url}/chat/completions", json=body, headers=headers) as r:
                        text = await r.text()
                        if r.status == 400 and self._required_ok and "tool_choice" in text:
                            self._required_ok = False
                            body["tool_choice"] = "auto"
                            continue
                        if r.status >= 500 or r.status == 429:
                            last_err = f"HTTP {r.status}: {text[:300]}"
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                        if r.status != 200:
                            raise ModelError(f"model server said HTTP {r.status}: {text[:500]}")
                        try:
                            doc = json.loads(text)
                        except ValueError:
                            raise ModelError(f"model server sent something that is not JSON: {text[:200]}") from None
                break
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as e:
                last_err = f"{type(e).__name__}: {e}"
                await asyncio.sleep(1.5 * (attempt + 1))
        else:
            raise ModelError(f"model server unreachable at {self.base_url} ({last_err})")
        try:
            msg = doc["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise ModelError(f"model reply without a message: {str(doc)[:300]}") from None
        calls = []
        for i, c in enumerate(msg.get("tool_calls") or []):
            fn = c.get("function") or {}
            args = fn.get("arguments")
            calls.append({"id": c.get("id") or f"call_{i}", "name": fn.get("name") or "",
                          "arguments": args if isinstance(args, str) else json.dumps(args or {})})
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
        return Reply(content=msg.get("content") or "", reasoning=reasoning, tool_calls=calls,
                     usage=doc.get("usage") or {}, seconds=time.monotonic() - t0)


@dataclass
class Task:
    id: str
    text: str
    source: str = "ui"
    state: str = "queued"  # queued | running | waiting_user | done | failed | stopped
    created: float = field(default_factory=time.time)
    started: float = 0.0
    ended: float = 0.0
    answer: str = ""
    error: str = ""
    question: str = ""
    actions: int = 0
    steps: int = 0
    inbox: list[str] = field(default_factory=list)
    stop_requested: bool = False
    client_id: str = ""  # set for tasks typed in the laptop console: the hands grant those at once

    def public(self) -> dict:
        return {"id": self.id, "text": self.text, "source": self.source, "state": self.state, "created": self.created,
                "started": self.started, "ended": self.ended, "answer": self.answer, "error": self.error,
                "question": self.question, "actions": self.actions, "steps": self.steps}


Emit = Callable[[str, dict], None]


def result_text(res: dict) -> str:
    """A hands result as the model reads it."""
    status = res.get("status") or "failed"
    detail = str(res.get("detail") or "").strip()
    err = str(res.get("error") or "").strip()
    changed = res.get("changed") or {}
    seen = [k for k in ("url", "title", "dom", "pixels", "dialog") if changed.get(k)]
    if changed.get("new_tab"):
        seen.append(f"new tab {changed['new_tab']}")
    lead = {"done": "Done", "failed": "Failed", "blocked": "Blocked by the safety rules",
            "denied": "The user did not approve this", "stopped": "Stopped by the user"}.get(status, status)
    out = f"{lead}: {detail}" if detail else lead
    if err:
        out += f" ({err})"
    if status == "done":
        out += ". Changed: " + (", ".join(seen) if seen else "nothing visible")
    return out


def _action_key(action: dict) -> str:
    return json.dumps({k: v for k, v in action.items() if k != "element"}, sort_keys=True)


class SkydiveManager:
    """Tasks for one paired laptop: a queue, one running task at a time, follow-ups and stop."""

    def __init__(self, emit: Emit, model: ModelClient | None = None, new_id: Callable[[str], str] | None = None):
        self.emit = emit
        self.model = model or ModelClient()
        self.hands: Hands | None = None
        self.tasks: "OrderedDict[str, Task]" = OrderedDict()
        self.shots: "OrderedDict[str, bytes]" = OrderedDict()
        self.logs: dict[str, deque] = {}  # per task: the steps and actions the UI shows (memory only)
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._running: Task | None = None
        self._run_future: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._n = 0
        self._new_id = new_id or self._seq_id
        self.hands_wait_s = 120.0  # how long a task waits for the laptop to (re)connect before it fails
        self.model_wait_s = MODEL_WAIT_S
        self.model_state = "unknown"  # ready | loading | down, from the model server's /health (watch_model)
        self._model_watch: asyncio.Task | None = None
        self.wire = WIRE_FORMAT if WIRE_FORMAT in ("tools", "lines") else "tools"
        self.chain_max = CHAIN_MAX
        self.clocks_log = CLOCKS_LOG
        self._chains_ok = True  # off when the hands turn down chained acts (an older daemon): one act per look

    def _seq_id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{int(time.time()):x}{self._n:03d}"

    # -------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(self._work(), name="skydive-worker")

    async def close(self) -> None:
        for t in (self._run_future, self._worker, self._model_watch):
            if t and not t.done():
                t.cancel()
        for t in (self._run_future, self._worker, self._model_watch):
            if t:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        aclose = getattr(self.model, "aclose", None)
        if aclose:
            try:
                await aclose()
            except Exception:
                pass

    def set_hands(self, hands: Hands | None) -> None:
        self.hands = hands
        self.emit("skydive.link", {"connected": bool(hands and hands.connected)})
        self._wake.set()
        if hands and hands.connected:
            self.watch_model()
            if self.model_state != "unknown":  # a new session hears the model's state at once, not at the next change
                asyncio.get_running_loop().create_task(self._notify_model(hands, self.model_state))

    # -------------------------------------------------- the model's health

    def watch_model(self) -> None:
        """Keep model_state current (and tell the UI and the laptop when it changes). Safe to call often."""
        if self._model_watch is None or self._model_watch.done():
            self._model_watch = asyncio.get_running_loop().create_task(self._watch_model(), name="skydive-model")

    async def _watch_model(self) -> None:
        while True:
            state = await self.model_health()
            await asyncio.sleep(MODEL_WATCH_S if state == "ready" else MODEL_POLL_S)

    async def model_health(self) -> str:
        probe = getattr(self.model, "health", None)  # a model object without one (tests, a custom client) is ready
        try:
            state = await probe() if probe else "ready"
        except Exception:
            state = "down"
        if state != self.model_state:
            self.model_state = state
            self.emit("skydive.model", {"state": state})
            hands = self.hands
            if hands and hands.connected:
                asyncio.get_running_loop().create_task(self._notify_model(hands, state))
        return state

    async def _notify_model(self, hands: Hands, state: str) -> None:
        try:
            await hands.notify("model", {"state": state})
        except Exception:
            pass

    async def _wait_model(self, task: Task) -> bool:
        """Wait (up to model_wait_s) while the model server loads or restarts. False if it never comes up."""
        if await self.model_health() == "ready":
            return True
        deadline = time.monotonic() + self.model_wait_s
        task.question = "Waiting for the model to finish loading on the box"
        self._publish(task)
        while await self.model_health() != "ready":
            if task.stop_requested:
                raise asyncio.CancelledError()
            if time.monotonic() > deadline:
                task.question = ""
                return False
            await asyncio.sleep(MODEL_POLL_S)
        task.question = ""
        self._publish(task)
        return True

    # -------------------------------------------------- user side

    def submit(self, text: str, source: str = "ui", client_id: str = "") -> Task:
        text = (text or "").strip()
        if not text:
            raise ValueError("the task is empty")
        if len(text) > 4000:
            raise ValueError("the task is longer than 4000 characters")
        task = Task(id=self._new_id("sk_"), text=text, source=source, client_id=client_id[:64])
        self.tasks[task.id] = task
        while len(self.tasks) > 200:
            old_id, old = next(iter(self.tasks.items()))
            if old.state in ("queued", "running", "waiting_user"):
                break
            self.tasks.pop(old_id)
            self.logs.pop(old_id, None)
        self._queue.put_nowait(task.id)
        self._publish(task)
        self.start()
        return task

    def message(self, task_id: str | None, text: str) -> Task:
        """A follow-up or correction. Goes to the given task, or the running one; with none running it is a new task."""
        text = (text or "").strip()
        if not text:
            raise ValueError("the message is empty")
        task = self.tasks.get(task_id or "") if task_id else self._running
        if task is None or task.state not in ("queued", "running", "waiting_user"):
            return self.submit(text, source="message")
        task.inbox.append(text)
        self._wake.set()
        return task

    def stop(self, task_id: str | None = None) -> list[Task]:
        hit = []
        for task in list(self.tasks.values()):
            if (task_id is None or task.id == task_id) and task.state in ("queued", "running", "waiting_user"):
                task.stop_requested = True
                if task.state == "queued":
                    self._finish(task, "stopped", error="stopped before it started")
                hit.append(task)
        if self._running and self._running in hit and self._run_future and not self._run_future.done():
            self._run_future.cancel()
        hands = self.hands
        if hands and hands.connected:  # the laptop latches STOP too, so input in flight is released at once
            asyncio.get_running_loop().create_task(self._stop_quiet(hands, task_id))
        self._wake.set()
        return hit

    async def _stop_quiet(self, hands: Hands, task_id: str | None) -> None:
        try:
            await hands.stop(task_id)
        except Exception:
            pass

    def state(self) -> dict:
        return {"connected": bool(self.hands and self.hands.connected),
                "running": self._running.id if self._running else None,
                "model": {"base_url": self.model.base_url, "name": self.model.model, "think": self.model.think,
                          "state": self.model_state},
                "tasks": [t.public() for t in reversed(self.tasks.values())][:50]}

    # -------------------------------------------------- internals

    def _log(self, kind: str, data: dict) -> None:
        """Emit a step/action event and keep it for the task's detail view."""
        log_ = self.logs.setdefault(data["task"], deque(maxlen=LOG_KEPT))
        log_.append({"kind": kind, "ts": round(time.time(), 3), **{k: v for k, v in data.items() if k != "task"}})
        self.emit(kind, data)

    def _publish(self, task: Task) -> None:
        self.emit("skydive.task", task.public())
        hands = self.hands
        if hands and hands.connected:
            asyncio.get_running_loop().create_task(self._notify_quiet(hands, task.public()))

    async def _notify_quiet(self, hands: Hands, public: dict) -> None:
        try:
            await hands.notify("task.update", {"task": public})
        except Exception:  # the hands may have just dropped; they get the state on reconnect
            pass

    def _finish(self, task: Task, state: str, answer: str = "", error: str = "") -> None:
        if task.state in ("done", "failed", "stopped"):
            return  # a task ends once; a late cancel (hub closing just after it finished) must not rewrite it
        task.state, task.ended = state, time.time()
        task.answer, task.error, task.question = answer or task.answer, error or task.error, ""
        self._publish(task)
        hands = self.hands
        if hands and hands.connected and task.started:
            asyncio.get_running_loop().create_task(self._end_quiet(hands, task.id, state))

    async def _end_quiet(self, hands: Hands, task_id: str, state: str) -> None:
        try:
            await hands.end_task(task_id, state)
        except Exception:
            pass

    def keep_shot(self, b64: str) -> str:
        import base64

        sid = self._new_id("shot_")
        try:
            self.shots[sid] = base64.b64decode(b64)
        except ValueError:
            return ""
        while len(self.shots) > SHOTS_KEPT:
            self.shots.popitem(last=False)
        return sid

    async def _work(self) -> None:
        while True:
            task_id = await self._queue.get()
            task = self.tasks.get(task_id)
            if task is None or task.state != "queued":
                continue
            self._running = task
            self._run_future = asyncio.get_running_loop().create_task(self._run(task), name=f"skydive-{task.id}")
            try:
                await self._run_future
            except asyncio.CancelledError:
                if not task.stop_requested:  # the manager itself is closing
                    self._finish(task, "stopped", error="the hub is shutting down")
                    raise
                self._finish(task, "stopped", error="stopped by the user")
            except Exception as e:  # a bug must not kill the worker; it ends this task
                log.exception("skydive task %s crashed", task.id)
                self._finish(task, "failed", error=f"internal error: {e}")
            finally:
                self._running = None
                self._run_future = None

    async def _wait_hands(self, task: Task) -> Hands:
        deadline = time.monotonic() + self.hands_wait_s
        while not (self.hands and self.hands.connected):
            if time.monotonic() > deadline:
                raise HandsGone("the laptop is not connected")
            task.question = "Waiting for the laptop to connect"
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        task.question = ""
        return self.hands

    async def _wait_user(self, task: Task, question: str) -> str | None:
        task.state, task.question = "waiting_user", question
        self._publish(task)
        deadline = time.monotonic() + ASK_TIMEOUT_S
        while not task.inbox:
            if task.stop_requested or time.monotonic() > deadline:
                return None
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
        task.state, task.question = "running", ""
        self._publish(task)
        return task.inbox.pop(0)

    async def _run(self, task: Task) -> None:
        task.state, task.started = "running", time.time()
        self._publish(task)
        if not await self._wait_model(task):  # a task sent while the box is still loading the model waits for it
            return self._finish(task, "failed", error=f"the model did not come up on the box within "
                                                      f"{self.model_wait_s / 60:.0f} minutes")
        try:
            hands = await self._wait_hands(task)
            task.question = "Waiting for you to accept this task on the laptop" if task.source != "console" else ""
            self._publish(task)
            grant = await hands.start_task({"id": task.id, "text": task.text, "origin": task.source,
                                            "client_id": task.client_id})
        except (HandsGone, asyncio.TimeoutError) as e:
            return self._finish(task, "failed", error=f"the laptop did not take the task ({e or 'no answer'})")
        task.question = ""
        if not grant.get("granted"):
            return self._finish(task, "failed", error=f"the laptop refused the task: {grant.get('reason') or 'not accepted'}")
        self._publish(task)
        budget_start = time.time()  # the time limit starts at the grant, not while the model or laptop was awaited
        history: list[dict] = [{"role": "system", "content": P.system_prompt(self.wire, self.chain_max)},
                               P.task_message(task.text)]
        st = _LoopState()
        while True:
            if task.stop_requested:
                raise asyncio.CancelledError()
            if time.time() - budget_start > MAX_TASK_S:
                return self._finish(task, "failed", error=f"stopped after {MAX_TASK_S / 60:.0f} minutes (time limit)")
            if task.actions >= MAX_ACTIONS:
                if st.final_round:
                    return self._finish(task, "failed", error=f"stopped after {MAX_ACTIONS} actions (step limit)")
                st.final_round = True
                st.note = (f"You have used all {MAX_ACTIONS} actions of this task. Look at this screen and answer now with "
                           "what you have found (say what is still missing); no further action will run.")
            if task.inbox:
                st.next_obs = None  # the user may have done something: look again
            while task.inbox:
                history.append(P.user_interjection(task.inbox.pop(0)))
            t_look = time.monotonic()
            obs_src = "observe"
            try:
                hands = await self._wait_hands(task)
                if st.next_obs is not None:  # the hands sent this look inside the last result (docs/SKYDIVE.md 3.5)
                    obs, st.next_obs, obs_src = st.next_obs, None, "result"
                else:
                    obs = await hands.observe(task.id, tab=None, shot=True)
            except HandsGone as e:
                return self._finish(task, "failed", error=str(e))
            except asyncio.TimeoutError:
                return self._finish(task, "failed", error="the laptop did not send an observation in time")
            obs_ms = _ms(t_look)
            if obs.get("status") in ("stopped", "refused"):
                task.stop_requested = obs.get("status") == "stopped"
                if task.stop_requested:
                    raise asyncio.CancelledError()
                return self._finish(task, "failed", error=obs.get("error") or "the laptop refused to observe")
            st.acted_since_look = False
            shot = obs.get("shot") or {}
            vp = obs.get("viewport") or {}
            w, h = int(shot.get("w") or vp.get("w") or 0), int(shot.get("h") or vp.get("h") or 0)
            ids = frozenset(int(e["id"]) for e in obs.get("elements") or [] if isinstance(e.get("id"), int))
            tabs = frozenset(str(t.get("id")) for t in obs.get("tabs") or [] if t.get("id"))
            frame = A.Shot(w=w, h=h, element_ids=ids, tab_ids=tabs) if (w and h) else None
            shot_id = self.keep_shot(shot["b64"]) if shot.get("b64") else ""
            history.append(P.observation_message(obs, st.note))
            st.note = ""
            task.steps += 1
            out = await self._turn(task, hands, obs, frame, history, st, shot_id=shot_id,
                                   clocks={"obs_ms": obs_ms, "obs_src": obs_src})
            if out is not None:
                state, answer, error = out
                return self._finish(task, state, answer=answer, error=error)

    async def _events(self, messages: list[dict], tools: list[dict] | None):
        """The model's reply as StreamEvents. A model without `stream` (a test fake, a server without SSE) is
        asked with `chat` and its whole reply is replayed as events."""
        stream = getattr(self.model, "stream", None)
        if stream is not None:
            agen = stream(messages, tools)
            try:
                async for ev in agen:
                    yield ev
            finally:
                await agen.aclose()
            return
        reply = await self.model.chat(messages, tools if tools is not None else [])
        if reply.reasoning:
            yield StreamEvent("reasoning", text=reply.reasoning)
        if reply.content:
            yield StreamEvent("content", text=reply.content)
        for c in reply.tool_calls:
            yield StreamEvent("call", call=c)
        yield StreamEvent("end", finish="stop", usage=reply.usage or {})

    async def _act(self, hands: Hands, task_id: str, obs_id: str, action: dict, why: str, chain: int,
                   observe: dict | None) -> dict:
        extra: dict = {}
        if chain:
            extra["chain"] = chain
        if observe:
            extra["observe"] = observe
        return await hands.act(task_id, obs_id, action, why=why, timeout=ACT_TIMEOUT_S, **extra)

    async def _turn(self, task: Task, hands: Hands, obs: dict, frame: A.Shot | None, history: list[dict],
                    st: "_LoopState", shot_id: str, clocks: dict) -> tuple[str, str, str] | None:
        """One model reply on one observation, its actions run while it streams (docs/SKYDIVE.md 3.5).

        Returns None to look again, or (state, answer, error) to end the task. Raises CancelledError on STOP.
        """
        lines_mode = self.wire == "lines"
        limit = self.chain_max if self._chains_ok else 1
        t0 = time.monotonic()
        got: dict = {"content": "", "reasoning": "", "calls": [], "finish": "", "usage": {}, "timings": {},
                     "error": None, "ended": False, "first_ms": None, "first_cmd_ms": None, "end_ms": None, "cut": ""}
        q: asyncio.Queue = asyncio.Queue()
        msgs = P.trim(history)
        tools = None if lines_mode else A.TOOLS

        def put(item: _Item) -> None:
            if got["first_cmd_ms"] is None and item.kind == "call":
                got["first_cmd_ms"] = _ms(t0)
            q.put_nowait(item)

        async def produce() -> None:
            parser = A.LineParser(frame, A.element_index(obs)) if lines_mode else None
            try:
                async for ev in self._events(msgs, tools):
                    if got["first_ms"] is None and ev.kind in ("content", "reasoning", "call"):
                        got["first_ms"] = _ms(t0)
                    if ev.kind == "reasoning":
                        got["reasoning"] += ev.text
                    elif ev.kind == "content":
                        got["content"] += ev.text
                        if parser:
                            for ln in parser.feed(ev.text):
                                put(_Item.from_line(ln))
                    elif ev.kind == "call" and ev.call and not lines_mode:
                        c = dict(ev.call)
                        c["id"] = c.get("id") or f"call_{len(got['calls'])}"
                        got["calls"].append(c)
                        put(_Item(kind="call", raw=f"{c['name']}({' '.join(str(c['arguments']).split())[:200]})",
                                  name=c["name"], arguments=c["arguments"], call_id=c["id"],
                                  parsed=A.parse_call(c["name"], c["arguments"], frame)))
                    elif ev.kind == "end":
                        got.update(finish=ev.finish, usage=ev.usage or {}, timings=ev.timings or {})
                if parser:
                    if got["finish"] == "length" and parser.buffer.strip():
                        got["cut"], parser.buffer = parser.buffer.strip(), ""
                    for ln in parser.flush():
                        put(_Item.from_line(ln))
            except ModelError as e:
                got["error"] = e
            finally:
                got["ended"], got["end_ms"] = True, _ms(t0)
                q.put_nowait(None)

        producer = asyncio.create_task(produce(), name=f"skydive-reply-{task.id}")

        def stop_reply() -> None:
            if not producer.done():
                producer.cancel()

        rows: list[tuple[_Item, str]] = []
        prose: list[str] = []
        acts: list[dict] = []
        k = 0
        broken = ""
        answered: str | None = None
        obs_id = str(obs.get("obs_id") or "")
        try:
            while True:
                item = await q.get()
                if item is None:
                    break
                if item.kind == "prose":
                    prose.append(item.raw)
                    continue
                if answered is not None:
                    rows.append((item, "Skipped: the task was answered."))
                    continue
                if broken or k >= limit:
                    why = broken or f"at most {limit} action(s) run from one reply"
                    rows.append((item, f"Skipped: {why}. Look at the new observation."))
                    stop_reply()
                    continue
                if task.stop_requested:
                    raise asyncio.CancelledError()
                if task.inbox:
                    broken = "the user sent a correction"
                    st.next_obs = None
                    rows.append((item, "Skipped: the user sent a correction meanwhile. Read it and look again."))
                    stop_reply()
                    continue
                parsed = item.parsed or A.Parsed("error", text="unreadable")
                if parsed.kind == "error":
                    rows.append((item, f"Not done, invalid call: {parsed.text}"))
                    broken = "an earlier line was invalid"
                    stop_reply()
                    continue
                if parsed.kind == "answer":
                    if st.acted_since_look:
                        rows.append((item, "Not accepted yet: an action ran after your last look. "
                                           "Check the new observation, then answer again."))
                        st.note = "Check that the task is really done before answering."
                        broken = "the answer came before a fresh look"
                        stop_reply()
                        continue
                    rows.append((item, "Answer delivered to the user."))
                    answered = parsed.text
                    stop_reply()
                    continue
                if parsed.kind == "ask":
                    stop_reply()  # the rest of the plan waits for the answer
                    reply_text = await self._wait_user(task, parsed.text)
                    if reply_text is None:
                        if task.stop_requested:
                            raise asyncio.CancelledError()
                        rows.append((item, "No answer from the user."))
                        self._history_turn(history, rows, got, prose, lines_mode)
                        return ("failed", "", "no answer from the user")
                    rows.append((item, f"The user answered: {reply_text}"))
                    broken = "you asked the user"
                    st.next_obs = None
                    continue
                if st.final_round:
                    rows.append((item, "Not done: this task has no actions left. Answer with what you have."))
                    broken = "no actions left"
                    stop_reply()
                    continue
                action = parsed.action or {}
                key = _action_key(action)
                if key == st.last_key and st.stuck >= REPEAT_FAIL - 1:
                    stop_reply()
                    rows.append((item, "Not run: the same action kept repeating without any change on screen."))
                    self._history_turn(history, rows, got, prose, lines_mode)
                    return ("failed", "", "the same action kept repeating without any change on screen")
                last_one = (k + 1 >= limit or action.get("kind") in LOOK_AFTER
                            or (got["ended"] and q.qsize() <= 1))
                want = {"shot": True, "max_elems": 150} if last_one else None
                t_act = time.monotonic()
                try:
                    res = await self._act(hands, task.id, obs_id, action, why=item.raw[:200],
                                          chain=k if self._chains_ok else 0, observe=want)
                except (HandsGone, asyncio.TimeoutError) as e:
                    why = "the laptop disconnected" if isinstance(e, HandsGone) else "the laptop did not answer in time"
                    rows.append((item, f"Unknown: {why}, so this step may or may not have happened. "
                                       "Look at the next observation."))
                    task.actions += 1
                    st.acted_since_look = True
                    st.next_obs = None
                    broken = why
                    stop_reply()
                    continue
                error = str(res.get("error") or "")
                if k > 0 and (error == "stale observation" or error.startswith("chain broken")):
                    if error == "stale observation":
                        self._chains_ok = False  # this laptop runs one act per look (an older hands daemon)
                    rows.append((item, f"Skipped: the laptop wants a fresh look first ({error})."))
                    broken = "the laptop wants a fresh look"
                    st.next_obs = res.get("obs") if isinstance(res.get("obs"), dict) else None
                    stop_reply()
                    continue
                k += 1
                task.actions += 1
                st.acted_since_look = True
                rows.append((item, result_text(res)))
                acts.append({"k": k - 1, "kind": action.get("kind"), "at_ms": round((t_act - t0) * 1000, 1),
                             "rtt_ms": _ms(t_act), "status": res.get("status"), "observe": bool(want),
                             "hands": res.get("clocks") or {}})
                self._log("skydive.action", {"task": task.id, "n": task.steps, "action": action,
                                             "result": {k2: v for k2, v in res.items() if k2 != "obs"}})
                status = res.get("status")
                if status == "stopped":
                    task.stop_requested = True
                    raise asyncio.CancelledError()
                st.next_obs = res.get("obs") if isinstance(res.get("obs"), dict) else None
                changed = res.get("changed") or {}
                if status != "done" or changed.get("url") or changed.get("new_tab") or changed.get("dialog"):
                    broken = "the screen changed or an earlier step did not go as planned"
                    stop_reply()
                no_change = status != "done" or not any(changed.get(k2) for k2 in ("url", "dom", "pixels", "new_tab", "dialog"))
                st.stuck = st.stuck + 1 if (key == st.last_key and no_change) else (1 if no_change else 0)
                st.last_key = key
                if st.stuck >= REPEAT_WARN:
                    st.note = "You have repeated the same action without any change on screen. Try something different."
        finally:
            stop_reply()
            await asyncio.gather(producer, return_exceptions=True)
        while not q.empty():  # lines that arrived after the reply was stopped
            item = q.get_nowait()
            if item is not None and item.kind == "call":
                rows.append((item, "Skipped: an earlier step ended this reply. Look at the new observation."))
        clocks.update(ttft_ms=got["first_ms"], first_cmd_ms=got["first_cmd_ms"], model_ms=got["end_ms"],
                      turn_ms=_ms(t0), acts=acts, llama=_llama_timings(got["timings"]), wire=self.wire,
                      chained=k, finish=got["finish"])
        self._log("skydive.step", {"task": task.id, "n": task.steps,
                                   "thought": (got["reasoning"] or got["content"])[-1200:],
                                   "calls": [{"name": it.name, "arguments": str(it.arguments)[:500]} for it, _ in rows],
                                   "shot_id": shot_id, "url": obs.get("url", ""), "title": obs.get("title", ""),
                                   "model_s": round((got["end_ms"] or 0) / 1000, 2), "usage": got["usage"],
                                   "clocks": clocks})
        self._write_clocks(task, clocks)
        err = got["error"]
        if err is not None and not acts and answered is None:
            # The model failed before anything ran: wait for a restarting server, then look again.
            if st.model_waits < MODEL_RETRIES and await self.model_health() != "ready":
                st.model_waits += 1
                history.pop()  # the observation: a fresh one follows
                if await self._wait_model(task):
                    return None
            return ("failed", "", str(err))
        if task.inbox and not acts and answered is None:  # the user corrected the task while the model was writing
            history.pop()
            return None
        if not rows:
            st.nudges += 1
            if st.nudges > MAX_NUDGES:
                return ("failed", "", "the model stopped calling tools" if not lines_mode
                        else "the model stopped writing command lines")
            if lines_mode:
                history.append({"role": "assistant", "content": got["content"] or "(empty reply)"})
                text = " ".join(" ".join(prose).split())[:600]
                hint = (f' If that was meant for the user, send it as one line: answer {json.dumps(text, ensure_ascii=False)}'
                        if text else "")
                history.append({"role": "user", "content": "Your reply had no command lines, so nothing ran and the user saw "
                                "nothing." + hint + " Otherwise reply with command lines only."})
            else:
                history.append({"role": "user", "content": "Call a tool to continue (or `answer` if the task is done)."})
            return None
        st.nudges = 0
        self._history_turn(history, rows, got, prose, lines_mode)
        if got["cut"]:
            st.note = (f"Your last reply was cut off, so its unfinished last line {got['cut'][:80]!r} did not run. "
                       "Keep replies shorter.")
        if err is not None:
            st.note = "The model's reply broke off; the lines that ran are listed. Look at this screen and go on."
        if answered is not None:
            return ("done", answered, "")
        return None

    def _history_turn(self, history: list[dict], rows: list[tuple["_Item", str]], got: dict, prose: list[str],
                      lines_mode: bool) -> None:
        """The reply and what became of each of its actions, as the model will read them next turn."""
        if lines_mode:
            history.append({"role": "assistant", "content": "\n".join(it.raw for it, _ in rows) or got["content"],
                            "_lines": [it.raw for it, _ in rows]})
            history.append(P.lines_results([(it.raw, text) for it, text in rows]))
            return
        answered = {it.call_id: text for it, text in rows}
        calls = got["calls"]
        history.append({"role": "assistant", "content": got["content"] or "",
                        "tool_calls": [{"id": c["id"], "type": "function",
                                        "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]})
        for c in calls:
            history.append({"role": "tool", "tool_call_id": c["id"],
                            "content": answered.get(c["id"], "Skipped: an earlier step ended this reply.")})

    def _write_clocks(self, task: Task, clocks: dict) -> None:
        if not self.clocks_log:
            return
        try:
            os.makedirs(os.path.dirname(self.clocks_log) or ".", exist_ok=True)
            with open(self.clocks_log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": round(time.time(), 3), "task": task.id, "n": task.steps, **clocks}) + "\n")
        except OSError as e:
            log.warning("could not write the clocks log: %s", e)


@dataclass
class _LoopState:
    final_round: bool = False  # the action limit was reached: one more look, and only an answer is accepted
    acted_since_look: bool = False
    nudges: int = 0
    last_key: str = ""
    stuck: int = 0
    note: str = ""
    model_waits: int = 0
    next_obs: dict | None = None  # a look the hands sent inside the last result


@dataclass
class _Item:
    """One command of a reply, from a tool call or a line, with its parse."""
    kind: str  # "call" | "prose"
    raw: str
    name: str = ""
    arguments: str = ""
    call_id: str = ""
    parsed: A.Parsed | None = None

    @classmethod
    def from_line(cls, ln: A.Line) -> "_Item":
        return cls(kind=ln.kind, raw=ln.raw, name=ln.name, arguments=ln.arguments, parsed=ln.parsed)


def _ms(t0: float) -> float:
    return round((time.monotonic() - t0) * 1000, 1)


def _llama_timings(t: dict) -> dict:
    """The parts of llama-server's `timings` worth keeping per step (prompt cache hits, prefill, decode)."""
    keys = ("cache_n", "prompt_n", "prompt_ms", "predicted_n", "predicted_ms", "predicted_per_second")
    return {k: t[k] for k in keys if k in (t or {})}
