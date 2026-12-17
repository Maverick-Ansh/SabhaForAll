"""Live Ira turns: stream the answer, the plan and every tool step to the tab that asked, as they happen.

`POST /api/ira/chat` waits for the whole ReAct loop and returns one JSON reply, so speech can only start
after the last token. A turn instead runs `IraManager.talk(..., turn=t)` as a detached task and publishes
events as they occur:

  ira.turn   {state, reply_id, lane}                    accepted -> working -> answering
  ira.feel   {...policy}                                 how Ira reads the moment (sabha/ira_feel.py)
  ira.step   {step_id, kind, label, state, ...}          upsert by step_id: context reads, model hops, tools
  ira.delta  {reply_id, index, text}                     append-only answer text that is safe to show/speak
  ira.note   {op_id, status, text, file}                 a memory write that actually committed
  ira.end    {state, message?, metrics, error?}          exactly once

Events go to the requesting tab over Server-Sent Events on the POST itself (no broadcast through the
global bus, so private answer text never reaches other subscribers). A dropped connection reattaches
with `GET /api/ira/turns/{id}?after=n`, which replays the turn's ring and then follows live. Turns are
detached from the HTTP request: losing the socket never cancels work; `POST .../cancel` does.

Answer text from the model is filtered by `SafeText` before publication: hidden reasoning, inline tool
call XML and partial tags are never published, even when split across arbitrary stream chunks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from typing import Any

from aiohttp import web

from .util import ApiError, new_id, now, short

log = logging.getLogger("sabha.ira_turns")

RING_MAX = 1200          # events kept per turn for replay (deltas are coalesced, so this is generous)
KEEP_FINISHED = 32       # finished turns kept for reconnect/snapshot
KEEP_FINISHED_S = 600
COALESCE_S = 0.03        # deltas are batched for at most 30 ms ...
COALESCE_CHARS = 96      # ... or 96 characters, whichever comes first
HEARTBEAT_S = 15.0

# ---------------------------------------------------------------- safe incremental text

# Blocks that are never shown or spoken: hidden reasoning and tool-call markup the parser missed.
_HIDDEN = (
    ("<think>", "</think>"),
    ("<thinking>", "</thinking>"),
    ("<tool_call>", "</tool_call>"),
    ("<tool_response>", "</tool_response>"),
    ("<function=", "</function>"),
    ("<|im_start|>", "<|im_end|>"),
)
_OPENERS = tuple(o for o, _ in _HIDDEN)
_STRAY = re.compile(r"</?(?:think|thinking|tool_call|tool_response|parameter[^>]*|function[^>]*)>|<\|im_(?:start|end)\|>")


class SafeText:
    """Incremental filter: feed arbitrary chunks, get back only text that is safe to publish.

    Holds back a trailing fragment that could be the start of a hidden-block opener (`<thi`, `<tool_`),
    drops everything inside hidden blocks, and strips stray closing tags."""

    def __init__(self) -> None:
        self.buf = ""
        self.closer: str | None = None  # inside a hidden block until this closer appears

    def feed(self, chunk: str) -> str:
        self.buf += chunk or ""
        out: list[str] = []
        while self.buf:
            if self.closer:
                end = self.buf.find(self.closer)
                if end < 0:
                    # keep only a tail that could be the start of the closer
                    keep = len(self.closer) - 1
                    self.buf = self.buf[-keep:] if keep > 0 else ""
                    break
                self.buf = self.buf[end + len(self.closer):]
                self.closer = None
                continue
            lt = self.buf.find("<")
            if lt < 0:
                out.append(self.buf)
                self.buf = ""
                break
            out.append(self.buf[:lt])
            rest = self.buf[lt:]
            opener = next((o for o in _OPENERS if rest.startswith(o)), None)
            if opener:
                self.closer = dict(_HIDDEN)[opener]
                self.buf = rest[len(opener):]
                continue
            if any(o.startswith(rest) for o in _OPENERS) or (len(rest) < 24 and ">" not in rest and re.match(r"</?[a-z_|]*$", rest)):
                self.buf = rest  # possibly an opener or a stray tag still arriving: wait for more
                break
            m = _STRAY.match(rest)
            if m:
                self.buf = rest[m.end():]
                continue
            out.append("<")
            self.buf = rest[1:]
        return _STRAY.sub("", "".join(out))

    def flush(self) -> str:
        """End of stream: release a held fragment unless it is (part of) hidden markup."""
        rest, self.buf = self.buf, ""
        if self.closer or any(o.startswith(rest) for o in _OPENERS) or rest.startswith("</"):
            return ""
        return _STRAY.sub("", rest)


# ---------------------------------------------------------------- lanes

# Anything that needs a tool, private data or fresh facts goes to the full agent. The fast lane is a
# conservative allowlist: short conversational turns that the model can answer from the chat alone.
_AGENT_HINTS = re.compile(
    r"\b(calendar|schedule|agenda|meeting|event|remind|reminder|alarm|todo|to-do|task|tasks|deadline|"
    r"email|e-mail|mail|inbox|message|text|whatsapp|telegram|call|phone|contact|send|reply|draft|"
    r"search|google|look\s*up|find|research|scout|price|prices|cost|buy|deal|order|book|flight|hotel|"
    r"weather|news|latest|today|tonight|tomorrow|yesterday|this\s+week|current|now|live|watch|track|monitor|"
    r"remember|forget|note|save|memory|memories|open\s+loop|commitment|playbook|"
    r"code|codex|repo|github|bug|paper|arxiv|study|desk|file|files|sheet|csv|pdf|"
    r"agent|agents|crew|gpu|gpus|model|models|colab|kaggle|fleet|worker|nirmana|workflow|run|start|launch|stop|"
    r"status|progress|done|finished|result|results|report|summar)\w*",
    re.I,
)
_FAST_OK = re.compile(
    r"^(hi|hey|hello|yo|namaste|good (morning|afternoon|evening|night)|thanks?|thank you|ok(ay)?|cool|nice|great|"
    r"how are you|what'?s up|who are you|tell me (a joke|something)|explain|what is|what are|what does|why does|why is|"
    r"how does|how do|define|meaning of|difference between|can you explain|help me (understand|think)|"
    r"rewrite|rephrase|translate|summari[sz]e this|motivate me|i feel|i'?m feeling|i am feeling)\b",
    re.I,
)


# After an instant acknowledgement ("On it."), a model lead-in that only acknowledges again is dropped,
# so she never says "Okay, let me check. Let me check."
# Only whole sentences made of acknowledgement phrases count: "Sure, your flight is at 6." or "Checking
# account: $40." are answers and are kept. Bare "Yes." / "Right." are answers too, so they are not listed.
_ACK_LEAD = r"(?:okay|ok|sure|alright|all right|got it|on it|haan|understood|hmm)"
_ACK_DO = (r"(?:let me (?:check|look|see|search|dig in|find out|take a look|look into (?:it|that|this)|look (?:that|it) up|"
           r"pull (?:that|it) up|check (?:that|this|on (?:that|it)))|one (?:sec|second|moment)|just a (?:sec|second|moment)|"
           r"give me a (?:sec|second|moment)|checking(?: (?:now|that|on (?:that|it)))?|looking(?: (?:now|into it|it up))?|on it)")
ACK_ECHO = re.compile(
    rf"^\s*(?:{_ACK_LEAD}[\s,!.\u2026-]*)*(?:{_ACK_DO}(?: (?:for you|now|right now|real quick))?)?[\s.!?\u2026]*$", re.I)
_TAGS = re.compile(r"^\s*((?:\[[a-z_-]+\]\s*)+)", re.I)


def is_ack_echo(sentence: str) -> bool:
    """True if a sentence (acting tags aside) only acknowledges: "Okay, let me check." / "[focused] One sec"."""
    body = _TAGS.sub("", sentence)
    return bool(body.strip(" \t\n.!?,\u2026-")) and bool(ACK_ECHO.match(body))


def choose_lane(text: str) -> str:
    """'fast' (no tools, lean prompt) or 'agent' (full ReAct loop). Deterministic and conservative."""
    t = (text or "").strip()
    if not t or len(t) > 220 or "\n" in t or "http" in t.lower():
        return "agent"
    if _AGENT_HINTS.search(t):
        return "agent"
    return "fast" if _FAST_OK.search(t) else "agent"


# ---------------------------------------------------------------- turn

class Turn:
    def __init__(self, tid: str, *, text: str, source: str, request_id: str = "", signals: dict | None = None):
        self.id = tid
        self.text = text
        self.source = source
        self.request_id = request_id
        self.signals = signals or {}
        self.reply_id = new_id("im")
        self.created = now()
        self.t0 = time.perf_counter()
        self.n = 0
        self.events: list[dict] = []
        self.waiters: set[asyncio.Queue] = set()
        self.state = "accepted"
        self.lane = ""
        self.steps: dict[str, dict] = {}
        self.answer: list[str] = []      # published answer text, in order
        self.result: dict | None = None
        self.error = ""
        self.finished_at = 0.0
        self.task: asyncio.Task | None = None
        self.cancel_reason = ""
        self.marks: dict[str, float] = {}
        self._safe = SafeText()
        self._pending = ""
        self._pending_since = 0.0
        self._flush_handle: asyncio.TimerHandle | None = None
        self._delta_index = 0
        self._hop_has_text = False
        self._echo: str | None = None    # held first sentence after an ack, while it may be an echo
        self.ack = ""                     # the instant acknowledgement said for this turn, if any

    # ---- timing
    def ms(self) -> int:
        return int((time.perf_counter() - self.t0) * 1000)

    def mark(self, name: str) -> None:
        self.marks.setdefault(name, round((time.perf_counter() - self.t0) * 1000, 1))

    # ---- events
    @property
    def done(self) -> bool:
        return self.state in ("done", "partial", "cancelled", "failed")

    def emit(self, type_: str, payload: dict) -> dict:
        if self.done and type_ != "ira.end":
            return {}
        if type_ != "ira.delta":
            self._flush_now()  # keep order: text published before a step stays before it
        self.n += 1
        ev = {"type": type_, "turn_id": self.id, "n": self.n, "at_ms": self.ms(), "payload": payload}
        self.events.append(ev)
        if len(self.events) > RING_MAX:
            del self.events[: len(self.events) - RING_MAX]
        for q in list(self.waiters):
            q.put_nowait(ev)
        return ev

    def set_state(self, state: str, **extra) -> None:
        if self.state == state:
            return
        self.state = state
        self.emit("ira.turn", {"state": state, "reply_id": self.reply_id, "lane": self.lane, **extra})

    def step(self, step_id: str, label: str, state: str = "running", *, kind: str = "step", **extra) -> None:
        """Upsert one visible step. States: queued running waiting succeeded partial failed cancelled."""
        if self._echo:
            self._release("", final=True)  # words held by the echo guard go out before the step
        cur = self.steps.get(step_id)
        if cur is None:
            cur = {"step_id": step_id, "kind": kind, "label": short(label, 120), "state": state, "started_ms": self.ms()}
            self.steps[step_id] = cur
        else:
            if label:
                cur["label"] = short(label, 120)
            cur["state"] = state
        if state not in ("queued", "running", "waiting"):
            cur["elapsed_ms"] = self.ms() - cur["started_ms"]
        for k, v in extra.items():
            if v is not None:
                cur[k] = v
        self.emit("ira.step", dict(cur))

    # ---- answer text
    def acknowledge(self, text: str) -> None:
        """Say a short acknowledgement now, and drop the model's own lead-in if it only repeats one."""
        self.ack = text.strip()
        self._queue(self.ack + " ")
        self._flush_now()
        self._echo = ""

    def model_text(self) -> str:
        """What the model itself has said so far: the published answer without the acknowledgement. Retry and
        fallback decisions use this; a turn that only said "On it." has not answered yet."""
        t = self.answer_text()
        if self.ack and t.startswith(self.ack):
            t = t[len(self.ack):]
        return t.strip()

    def publish(self, piece: str) -> None:
        """Feed raw model text; publishes only safe text, coalesced into ~30 ms batches."""
        safe = self._safe.feed(piece)
        if safe:
            self._release(safe)

    def _release(self, safe: str, final: bool = False) -> None:
        if self._echo is None:
            self._queue(safe)
            return
        self._echo += safe
        m = re.search(r"[.!?\u2026]+\s", self._echo)
        if not m and len(self._echo) < 90 and not final:
            return  # first sentence still open
        if final and not self._echo.strip():
            self._echo = ""  # a hop with no words (a tool call): keep guarding the next hop's first sentence
            return
        held, self._echo = self._echo, None
        cut = m.end() if m else len(held)
        first, rest = held[:cut], held[cut:]
        if is_ack_echo(first):
            tags = _TAGS.match(first)
            first, rest = (tags.group(1) if tags else ""), rest.lstrip()  # keep the acting cue, drop the words
        if first.strip() or rest:
            self._queue(first + rest)

    def end_hop(self) -> None:
        """A model call finished: release any held fragment and separate the next hop's text."""
        tail = self._safe.flush()
        if tail or self._echo is not None:
            self._release(tail, final=True)
        self._flush_now()
        self._safe = SafeText()
        self._hop_has_text = False

    def _queue(self, text: str) -> None:
        if not self._hop_has_text and self.answer and not self.answer[-1].endswith((" ", "\n")):
            text = " " + text.lstrip()  # a new hop continues the spoken paragraph
        self._hop_has_text = True
        if not self._pending:
            self._pending_since = time.perf_counter()
        self._pending += text
        if not self.marks.get("first_text"):
            self.mark("first_text")
            self._flush_now()  # the very first words go out at once
            return
        if len(self._pending) >= COALESCE_CHARS:
            self._flush_now()
        elif self._flush_handle is None:
            try:
                self._flush_handle = asyncio.get_running_loop().call_later(COALESCE_S, self._flush_now)
            except RuntimeError:
                self._flush_now()

    def _flush_now(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        if not self._pending or self.done:
            self._pending = ""
            return
        text, self._pending = self._pending, ""
        if self.state != "answering":
            self.state = "answering"
            self.n += 1
            ev = {"type": "ira.turn", "turn_id": self.id, "n": self.n, "at_ms": self.ms(),
                  "payload": {"state": "answering", "reply_id": self.reply_id, "lane": self.lane}}
            self.events.append(ev)
            for q in list(self.waiters):
                q.put_nowait(ev)
        self.answer.append(text)
        self.emit("ira.delta", {"reply_id": self.reply_id, "index": self._delta_index, "text": text})
        self._delta_index += 1

    def answer_text(self) -> str:
        return "".join(self.answer).strip()

    # ---- end
    def finish(self, state: str, *, message: dict | None = None, result: dict | None = None, error: str = "") -> None:
        if self.done:
            return
        self.end_hop()
        self.mark("end")
        self.result = result
        self.error = error
        payload: dict[str, Any] = {"state": state, "reply_id": self.reply_id, "metrics": dict(self.marks), "lane": self.lane}
        if message:
            payload["message"] = message
        if result and result.get("approvals"):
            payload["approvals"] = result["approvals"]
        if error:
            payload["error"] = short(error, 200)
        self.n += 1
        ev = {"type": "ira.end", "turn_id": self.id, "n": self.n, "at_ms": self.ms(), "payload": payload}
        self.events.append(ev)
        self.state = state
        self.finished_at = now()
        for q in list(self.waiters):
            q.put_nowait(ev)

    def snapshot(self) -> dict:
        return {
            "turn_id": self.id,
            "state": self.state,
            "lane": self.lane,
            "reply_id": self.reply_id,
            "cursor": self.n,
            "text": self.answer_text(),
            "steps": list(self.steps.values()),
            "result": self.result,
            "error": self.error,
            "metrics": dict(self.marks),
        }

    async def follow(self, after: int = 0):
        """Replay events after `after`, then live ones, until ira.end."""
        q: asyncio.Queue = asyncio.Queue()
        # Register before reading the ring, with no await in between, so nothing slips through.
        self.waiters.add(q)
        try:
            last = after
            for ev in list(self.events):
                if ev["n"] > last:
                    last = ev["n"]
                    yield ev
                    if ev["type"] == "ira.end":
                        return
            if self.done:
                return
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), HEARTBEAT_S)
                except asyncio.TimeoutError:
                    yield None  # heartbeat
                    continue
                if ev["n"] <= last:
                    continue
                last = ev["n"]
                yield ev
                if ev["type"] == "ira.end":
                    return
        finally:
            self.waiters.discard(q)


class TurnRegistry:
    """Live and recently finished turns for one hub. One live turn at a time: a new turn supersedes
    (cancels) the one still running, the way speaking over someone does."""

    def __init__(self, ira_mgr):
        self.ira = ira_mgr
        self.turns: OrderedDict[str, Turn] = OrderedDict()
        self.by_request: dict[str, str] = {}

    def _prune(self) -> None:
        finished = [t for t in self.turns.values() if t.done]
        cutoff = now() - KEEP_FINISHED_S
        drop = [t.id for t in finished if t.finished_at < cutoff]
        extra = len(finished) - len(drop) - KEEP_FINISHED
        if extra > 0:
            drop += [t.id for t in finished if t.id not in drop][:extra]
        for tid in drop:
            t = self.turns.pop(tid, None)
            if t and t.request_id:
                self.by_request.pop(t.request_id, None)

    def live(self) -> Turn | None:
        return next((t for t in reversed(self.turns.values()) if not t.done), None)

    def get(self, tid: str) -> Turn:
        t = self.turns.get(tid)
        if not t:
            raise ApiError(404, "turn not found")
        return t

    def start(self, body: dict) -> Turn:
        text = str(body.get("text") or "").strip()
        if not text:
            raise ApiError(400, "message is empty")
        if len(text) > 8000:
            raise ApiError(413, "message too long")
        source = str(body.get("source") or "text")
        if source not in ("text", "voice", "web"):
            source = "text"
        rid = str(body.get("request_id") or "")[:96]
        if rid and rid in self.by_request and self.by_request[rid] in self.turns:
            old = self.turns[self.by_request[rid]]
            if old.text != text:
                raise ApiError(409, "request_id reused with a different message")
            return old  # a retried start after a lost response: same turn, no duplicate work
        signals = body.get("signals") if isinstance(body.get("signals"), dict) else {}
        prev = self.live()
        if prev:
            self.cancel(prev.id, "superseded")
        self._prune()
        t = Turn(new_id("it"), text=text, source=source, request_id=rid, signals=signals)
        self.turns[t.id] = t
        if rid:
            self.by_request[rid] = t.id
        t.emit("ira.turn", {"state": "accepted", "reply_id": t.reply_id, "lane": ""})
        t.task = asyncio.create_task(self._run(t))
        return t

    async def _run(self, t: Turn) -> None:
        try:
            out = await self.ira.talk(t.text, source=t.source, turn=t)
            msg = (out or {}).get("message")
            t.finish("done", message=msg, result=out)
        except asyncio.CancelledError:
            t.finish("cancelled", error=t.cancel_reason or "cancelled")
            self.ira.on_turn_cancelled(t)
        except ApiError as e:
            t.finish("failed", error=e.message)
        except Exception as e:  # never leave a follower hanging
            log.exception("ira turn %s failed", t.id)
            t.finish("failed", error=f"{type(e).__name__}: {e}")

    def cancel(self, tid: str, reason: str = "stop") -> dict:
        t = self.get(tid)
        if not t.done and t.task and not t.task.done():
            t.cancel_reason = reason if reason in ("stop", "barge_in", "superseded") else "stop"
            t.task.cancel()
        return {"turn_id": t.id, "state": "cancelling" if not t.done else t.state}

    async def close(self) -> None:
        for t in list(self.turns.values()):
            if t.task and not t.task.done():
                t.task.cancel()
        await asyncio.gather(*(t.task for t in self.turns.values() if t.task), return_exceptions=True)


# ---------------------------------------------------------------- HTTP

async def _sse(request, turn: Turn, after: int) -> web.StreamResponse:
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
        "X-Ira-Turn": turn.id,
    })
    await resp.prepare(request)
    try:
        await resp.write(b": open\n\n")
        async for ev in turn.follow(after):
            if ev is None:
                await resp.write(b": hb\n\n")
                continue
            line = json.dumps(ev, ensure_ascii=False, default=str)
            await resp.write(f"id: {ev['n']}\ndata: {line}\n\n".encode("utf-8"))
    except (ConnectionResetError, asyncio.CancelledError):
        pass  # the tab went away; the turn keeps running and can be followed again
    return resp


def add_routes(router: web.UrlDispatcher, hub_of, body_of) -> None:
    def reg(request) -> TurnRegistry:
        return hub_of(request).ira.turns

    async def post_turn(request):
        b = await body_of(request)
        t = reg(request).start(b)
        if b.get("stream") is False:
            return web.json_response({"turn_id": t.id, "reply_id": t.reply_id, "state": t.state, "cursor": t.n}, status=202)
        return await _sse(request, t, 0)

    async def get_turn(request):
        t = reg(request).get(request.match_info["id"])
        if request.query.get("snapshot"):
            return web.json_response(t.snapshot(), headers={"Cache-Control": "no-store"})
        try:
            after = max(0, int(request.query.get("after", "0")))
        except ValueError:
            raise ApiError(400, "after must be an integer") from None
        return await _sse(request, t, after)

    async def post_cancel(request):
        b = await body_of(request)
        return web.json_response(reg(request).cancel(request.match_info["id"], str(b.get("reason") or "stop")))

    async def get_live(request):
        t = reg(request).live()
        return web.json_response({"turn": t.snapshot() if t else None})

    router.add_post("/api/ira/turns", post_turn)
    router.add_get("/api/ira/turns/live", get_live)
    router.add_get("/api/ira/turns/{id}", get_turn)
    router.add_post("/api/ira/turns/{id}/cancel", post_cancel)
