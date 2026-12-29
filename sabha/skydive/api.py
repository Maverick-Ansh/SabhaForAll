"""The hub's side of Skydive: the hands link socket and the REST routes (docs/SKYDIVE.md 3.3, 3.4, 7).

`/api/skydive/link` is the only Sabha route without the Sabha token: the pairing-key handshake authenticates it
instead (sabha/skydive/protocol.py). Everything else needs the token like every other route.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field

from aiohttp import WSMsgType, web

from . import protocol
from .brain import ACT_TIMEOUT_S, GRANT_TIMEOUT_S, HandsGone, SkydiveManager

log = logging.getLogger("sabha.skydive.api")

LINK_PATH = "/api/skydive/link"
PREAUTH_TIMEOUT_S = 10.0
APPROVAL_EXTRA_S = 300.0  # an act waiting for a person may take this much longer (SKYDIVE.md 3.4)
HANDSHAKES_PER_MIN = 30
SOCKET_REPLACED = 4002
SOCKET_PROTOCOL = 4001
SOCKET_DEAD = 4003
REPLY_TYPES = frozenset({"obs", "result", "task.grant", "stop.ack", "tabs", "error"})


@dataclass
class _Pending:
    future: asyncio.Future
    deadline: float
    kind: str
    asked: bool = False


@dataclass
class HandsLink:
    """One authenticated laptop session. Implements brain.Hands."""

    ws: web.WebSocketResponse
    channel: protocol.Channel
    device: str
    session: str
    connected: bool = True
    status: dict = field(default_factory=dict)
    last_seen: float = field(default_factory=time.monotonic)
    _pending: dict[str, _Pending] = field(default_factory=dict)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _n: int = 0

    # -------------------------------------------------- sending

    async def send(self, frame: dict) -> None:
        if not self.connected:
            raise HandsGone("the laptop is not connected")
        async with self._send_lock:  # sealing and sending under one lock keeps sequence numbers in wire order
            try:
                await self.ws.send_str(self.channel.seal(frame))
            except (ConnectionError, RuntimeError) as e:
                self.connected = False
                raise HandsGone(f"send failed: {e}") from None

    async def request(self, t: str, body: dict, timeout: float) -> dict:
        self._n += 1
        rid = f"r{self._n}"
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = _Pending(fut, time.monotonic() + timeout, t)
        try:
            await self.send({"t": t, "id": rid, **body})
            return await fut
        finally:
            self._pending.pop(rid, None)

    # -------------------------------------------------- brain.Hands

    async def start_task(self, task: dict, timeout: float = GRANT_TIMEOUT_S + 30.0) -> dict:
        # The laptop answers every task.start itself (its own offer timeout is GRANT_TIMEOUT_S), so we wait a little
        # longer than it does: a grant given in the last second is then never lost.
        reply = await self.request("task.start", {"task": task}, timeout)
        if reply.get("t") == "error":
            return {"granted": False, "reason": str(reply.get("error") or "refused")}
        return {"granted": bool(reply.get("granted")), "reason": str(reply.get("reason") or "")}

    async def end_task(self, task_id: str, state: str) -> None:
        await self.send({"t": "task.end", "task": task_id, "state": state})

    async def observe(self, task_id: str, tab: str | None = None, shot: bool = True, max_elems: int = 150,
                      timeout: float = 20.0) -> dict:
        reply = await self.request("observe", {"task": task_id, "tab": tab, "shot": shot, "max_elems": max_elems}, timeout)
        if reply.get("t") == "error":
            return {"status": "stopped" if _is_stopped(reply) else "refused", "error": str(reply.get("error") or "")}
        return reply

    async def act(self, task_id: str, obs_id: str, action: dict, why: str = "", timeout: float = ACT_TIMEOUT_S,
                  chain: int = 0, observe: dict | None = None) -> dict:
        body = {"task": task_id, "obs_id": obs_id, "action": action, "why": why[:200]}
        if chain:  # docs/SKYDIVE.md 3.5: sent only when used, so an older hands daemon sees the act it knows
            body["chain"] = int(chain)
        if observe:
            body["observe"] = observe
        reply = await self.request("act", body, timeout)
        if reply.get("t") == "error":
            return {"status": "stopped" if _is_stopped(reply) else "failed", "detail": "", "changed": {},
                    "error": str(reply.get("error") or "the laptop refused this action")}
        return reply

    async def stop(self, task_id: str | None) -> None:
        await self.request("stop", {"task": task_id}, timeout=10.0)

    async def notify(self, t: str, body: dict) -> None:
        await self.send({"t": t, **body})

    # -------------------------------------------------- receiving

    def deliver(self, frame: dict) -> bool:
        """A reply to one of our requests. False if nobody is waiting for it (late, or never asked)."""
        p = self._pending.get(str(frame.get("re") or ""))
        if p is None or p.future.done():
            return False
        p.future.set_result(frame)
        return True

    def approval_asked(self, re: str) -> None:
        p = self._pending.get(re)
        if p is not None and p.kind == "act" and not p.asked:
            p.asked = True
            p.deadline = max(p.deadline, time.monotonic() + APPROVAL_EXTRA_S + ACT_TIMEOUT_S)

    def expire(self, now: float) -> None:
        for p in list(self._pending.values()):
            if now > p.deadline and not p.future.done():
                p.future.set_exception(asyncio.TimeoutError())

    def drop(self, why: str) -> None:
        self.connected = False
        for p in list(self._pending.values()):
            if not p.future.done():
                p.future.set_exception(HandsGone(why))
        self._pending.clear()


class Link:
    """Accepts laptop sessions for one SkydiveManager (one paired laptop; a new session replaces the old)."""

    def __init__(self, manager: SkydiveManager, key: bytes | None, boot_id: str):
        self.manager = manager
        self.key = key
        self.boot_id = boot_id
        self.current: HandsLink | None = None
        self.approvals: dict[str, dict] = {}
        self._attempts: list[float] = []

    def _rate_ok(self) -> bool:
        now = time.monotonic()
        self._attempts = [t for t in self._attempts if now - t < 60.0]
        self._attempts.append(now)
        return len(self._attempts) <= HANDSHAKES_PER_MIN

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if self.key is None:
            return web.json_response({"error": "skydive is not paired on this box: add the SKYDIVE_KEY secret"}, status=503)
        if request.headers.get("Origin"):  # browsers always send Origin; the hands never do
            return web.json_response({"error": "browsers cannot open the hands link"}, status=403)
        if not self._rate_ok():
            return web.json_response({"error": "too many attempts"}, status=429)
        ws = web.WebSocketResponse(max_msg_size=protocol.MAX_FRAME, autoping=True, heartbeat=None)
        await ws.prepare(request)
        link = None
        try:
            link = await self._handshake(ws)
            if link is None:
                return ws
            await self._serve(link)
        finally:
            if link is not None:
                link.drop("the laptop disconnected")
                if self.current is link:
                    self.current = None
                    self.manager.set_hands(None)
            if not ws.closed:
                await ws.close()
        return ws

    async def _recv_plain(self, ws: web.WebSocketResponse) -> dict | None:
        msg = await asyncio.wait_for(ws.receive(), timeout=PREAUTH_TIMEOUT_S)
        if msg.type != WSMsgType.TEXT or len(msg.data) > 4096:
            return None
        try:
            obj = json.loads(msg.data)
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None

    async def _handshake(self, ws: web.WebSocketResponse) -> HandsLink | None:
        assert self.key is not None
        try:
            hello = await self._recv_plain(ws)
            if hello is None:
                await ws.close(code=SOCKET_PROTOCOL, message=b"expected hello")
                return None
            challenge, nh, nb = protocol.hub_challenge(self.key, hello)
            await ws.send_str(json.dumps(challenge))
            auth = await self._recv_plain(ws)
            if auth is None:
                await ws.close(code=SOCKET_PROTOCOL, message=b"expected auth")
                return None
            channel = protocol.hub_verify(self.key, nh, nb, auth)
        except asyncio.TimeoutError:
            await ws.close(code=SOCKET_PROTOCOL, message=b"handshake timed out")
            return None
        except protocol.ProtocolError as e:
            log.warning("skydive: refused a hands handshake: %s", e)
            await asyncio.sleep(1.0)  # slows down anyone trying keys
            await ws.close(code=SOCKET_PROTOCOL, message=b"handshake failed")
            return None
        session = protocol.nonce()[:12]
        link = HandsLink(ws=ws, channel=channel, device=str(hello.get("device") or "laptop")[:80], session=session)
        await link.send({"t": "ready", "session": session, "boot": self.boot_id})
        old, self.current = self.current, link
        if old is not None:  # the same laptop reconnected: the new authenticated session wins
            old.drop("replaced by a new session")
            await old.ws.close(code=SOCKET_REPLACED, message=b"replaced")
        self.manager.set_hands(link)
        log.info("skydive: laptop %r connected (session %s)", link.device, session)
        return link

    async def _serve(self, link: HandsLink) -> None:
        pinger = asyncio.get_running_loop().create_task(self._keepalive(link))
        try:
            async for msg in link.ws:
                if msg.type != WSMsgType.TEXT:
                    if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                        break
                    await link.ws.close(code=SOCKET_PROTOCOL, message=b"text frames only")
                    break
                try:
                    frame = link.channel.open(msg.data)
                except protocol.ProtocolError as e:
                    log.warning("skydive: closing the hands link: %s", e)
                    await link.ws.close(code=SOCKET_PROTOCOL, message=b"bad frame")
                    break
                link.last_seen = time.monotonic()
                if not self._dispatch(link, frame):
                    await link.ws.close(code=SOCKET_PROTOCOL, message=b"unexpected frame")
                    break
        finally:
            pinger.cancel()

    async def _keepalive(self, link: HandsLink) -> None:
        last_ping = 0.0
        while link.connected:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            link.expire(now)
            if now - link.last_seen > protocol.DEAD_S:
                log.info("skydive: laptop silent for %.0f s, closing", now - link.last_seen)
                link.drop("the laptop stopped answering")
                await link.ws.close(code=SOCKET_DEAD, message=b"no frames")
                return
            if now - last_ping >= protocol.PING_S:
                last_ping = now
                try:
                    await link.send({"t": "ping"})
                except HandsGone:
                    return

    def _dispatch(self, link: HandsLink, frame: dict) -> bool:
        t = frame.get("t")
        mgr = self.manager
        if t in REPLY_TYPES and "re" in frame:
            if not link.deliver(frame):  # a reply after we gave up waiting: harmless, but never acted on
                log.info("skydive: late or unknown reply %r to %r ignored", t, frame.get("re"))
            return True
        if t in ("ping", "pong"):
            return True
        if t == "status":
            link.status = {k: frame.get(k) for k in ("stopped", "chrome", "tabs", "caps") if k in frame}
            mgr.emit("skydive.link", {"connected": True, "device": link.device, **link.status})
            return True
        try:
            if t == "user.task":
                mgr.submit(str(frame.get("text") or ""), source="console", client_id=str(frame.get("client_id") or ""))
            elif t == "user.message":
                mgr.message(frame.get("task") or None, str(frame.get("text") or ""))
            elif t == "user.stop":
                mgr.stop(frame.get("task") or None)
            elif t == "approval.ask":
                approval = frame.get("approval") if isinstance(frame.get("approval"), dict) else {}
                link.approval_asked(str(frame.get("re") or ""))
                aid = str(approval.get("id") or "")
                if aid:
                    self.approvals[aid] = {**_public_approval(approval), "status": "pending"}
                    mgr.emit("skydive.approval", self.approvals[aid])
            elif t == "approval.done":
                aid = str(frame.get("id") or "")
                if aid in self.approvals:
                    done = self.approvals.pop(aid)
                    done.update(status="done", decision=str(frame.get("decision") or "expired"))
                    mgr.emit("skydive.approval", done)
            else:
                log.info("skydive: ignoring hands frame %r", t)
        except ValueError as e:  # an empty task or message from the console
            log.info("skydive: refused %s: %s", t, e)
        return True

    def public(self) -> dict:
        link = self.current
        return {"connected": bool(link and link.connected), "device": link.device if link else "",
                "status": dict(link.status) if link else {}, "boot": self.boot_id, "paired": self.key is not None,
                "approvals": list(self.approvals.values())}


def _is_stopped(reply: dict) -> bool:
    return "stopped" in (reply.get("status"), reply.get("code"), reply.get("error"))


def _public_approval(a: dict) -> dict:
    return {k: a.get(k) for k in ("id", "task", "reason", "target", "url", "expires")}


def _load_key() -> bytes | None:
    raw = os.environ.get("SKYDIVE_KEY", "")
    if not raw:
        return None
    try:
        return protocol.parse_key(raw)
    except ValueError:
        log.error("skydive: SKYDIVE_KEY is set but is not 64 hex characters; the laptop link is off")
        return None


def add_routes(r, hub_of, body_of) -> None:
    """Mount the Skydive routes. `hub_of(request).skydive` must be a Skydive instance."""

    def sk(request) -> "Skydive":
        return hub_of(request).skydive

    async def link(request):
        return await sk(request).link.handle(request)

    async def state(request):
        s = sk(request)
        s.manager.watch_model()
        link = s.link.public()
        return web.json_response({**s.manager.state(), "link": link, "approvals": link["approvals"]})

    async def create(request):
        body = await body_of(request)
        try:
            task = sk(request).manager.submit(str(body.get("text") or ""), source="ui")
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(task.public())

    async def message(request):
        body = await body_of(request)
        try:
            task = sk(request).manager.message(request.match_info["id"], str(body.get("text") or ""))
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(task.public())

    async def stop_one(request):
        hit = sk(request).manager.stop(request.match_info["id"])
        return web.json_response({"stopped": [t.id for t in hit]})

    async def stop_all(request):
        hit = sk(request).manager.stop(None)
        return web.json_response({"stopped": [t.id for t in hit]})

    async def task_detail(request):
        s = sk(request)
        task = s.manager.tasks.get(request.match_info["id"])
        if task is None:
            return web.json_response({"error": "no such task"}, status=404)
        return web.json_response({**task.public(), "log": list(s.manager.logs.get(task.id, []))})

    async def shot(request):
        data = sk(request).manager.shots.get(request.match_info["sid"])
        if data is None:
            return web.json_response({"error": "no such screenshot (only the last few are kept)"}, status=404)
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "private, no-store"})

    r.add_get(LINK_PATH, link)
    r.add_get("/api/skydive/state", state)
    r.add_post("/api/skydive/tasks", create)
    r.add_get("/api/skydive/tasks/{id}", task_detail)
    r.add_post("/api/skydive/tasks/{id}/message", message)
    r.add_post("/api/skydive/tasks/{id}/stop", stop_one)
    r.add_post("/api/skydive/stop", stop_all)
    r.add_get("/api/skydive/shots/{sid}.jpg", shot)


class Skydive:
    """What the hub holds: the manager (tasks, brain), the link, and the rendezvous publisher."""

    def __init__(self, emit, key: bytes | None = None, model=None):
        from .rendezvous import Publisher

        self.key = key if key is not None else _load_key()
        self.boot_id = protocol.nonce()[:16]
        self.manager = SkydiveManager(emit, model=model)
        self.link = Link(self.manager, self.key, self.boot_id)
        self.publisher = Publisher(self.key, self.boot_id) if self.key else None

    def announce(self, public_url: str) -> None:
        """Call once the tunnel's public URL is known (and again if it changes)."""
        if self.publisher and self.publisher.set_url(public_url):
            self.publisher.start()

    async def close(self) -> None:
        if self.publisher:
            await self.publisher.stop()
        if self.link.current is not None:
            self.link.current.drop("hub shutting down")
            try:
                await self.link.current.ws.close(code=1001, message=b"hub shutting down")
            except Exception:
                pass
        await self.manager.close()
