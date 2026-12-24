"""Sabha Hub integration & REST / Wire API for BattleField.

Mounted by `sabha/server.py` under `/api/battlefield/*`.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path

from aiohttp import web

from ..util import ApiError
from . import harness as H
from . import wire
from .arena import DOWN, Arena
from .observer import SabhaObserver
from .store import Store
from .tasks import TASKS


class BattlefieldManager:
    """Hub-owned lifecycle manager for BattleField Glass-Box Arena."""

    def __init__(self, hub):
        self.hub = hub
        self.dir = Path(hub.cfg.data_dir) / "battlefield"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.dir, token_fn=lambda: hub.drive.sync.token())
        engine_urls = os.environ.get("SABHA_BATTLEFIELD_ENGINE", "http://127.0.0.1:8801")
        engine_key = os.environ.get("BW_ENGINE_KEY", "")
        window = int(os.environ.get("SABHA_BATTLEFIELD_WINDOW", "32768"))
        self.arena = Arena(hub, self.dir, engine_urls, engine_key, self.store, window=window)
        self.observer = SabhaObserver(self)
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.observer.start()
        loop = asyncio.get_running_loop()
        loop.create_task(self._boot())

    async def _boot(self) -> None:
        await self.arena.open()
        await self.arena.refresh()
        if not self.hub.cfg.demo:
            asyncio.create_task(self.store.open())

    async def close(self) -> None:
        await self.observer.close()
        await self.arena.close()


def _bf(request) -> BattlefieldManager:
    return request.app["hub"].battlefield


def add_routes(r: web.UrlDispatcher, _hub, _body) -> None:
    def _mgr(request) -> BattlefieldManager:
        return _hub(request).battlefield

    async def get_state(request):
        bf = _mgr(request)
        got = await bf.arena.refresh()
        return web.json_response({
            "models": bf.arena.models,
            "gpu": got.get("gpu"),
            "mem": got.get("mem"),
            "engine_error": got.get("error"),
            "glass_online": got.get("glass_online", False),
            "fleet_online": got.get("fleet_online", 0),
            "swm": bf.arena.swm.status(),
            "harnesses": [{"id": k, "name": v, "ready": H.installed(k)} for k, v in H.KINDS.items()],
            "tasks": [{"id": k, "title": t["title"], "task": t["task"]} for k, t in TASKS.items()],
            "storage": bf.store.disk_usage(),
            "runs": bf.arena.list(),
        })

    async def create_run(request):
        bf = _mgr(request)
        await bf.arena.refresh()
        body = await _body(request)
        try:
            if body.get("mode") == "world":
                w = bf.arena.watch(body)
                return web.json_response({"id": w.id, "token": w.token})
            return web.json_response({"id": bf.arena.create(body).id})
        except ValueError as e:
            raise ApiError(400, str(e)) from None

    async def get_index(request):
        bf = _mgr(request)
        g = await bf.arena.log(request.match_info["id"])
        if not g:
            raise ApiError(404, "This replay is gone.")
        return web.json_response(g.build_index())

    async def get_log(request):
        bf = _mgr(request)
        g = await bf.arena.log(request.match_info["id"])
        if not g:
            raise ApiError(404, "This replay is gone.")
        n = int(request.query.get("n", 0))
        wait = float(request.query.get("wait", 0))
        if n >= len(g.lines) and g.open and wait:
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.ensure_future(g.wake.wait())), min(wait, 25))
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.05)
        out, size, e = [], 0, n
        while e < len(g.lines) and size < 3_000_000:
            out.append(g.lines[e])
            size += len(g.lines[e])
            e += 1
        resp = web.Response(
            text="\n".join(out),
            content_type="application/x-ndjson",
            headers={
                "x-next": str(e),
                "x-open": "1" if g.open else "0",
                "x-total": str(len(g.lines)),
                "cache-control": "no-store",
            },
        )
        return resp

    async def get_events(request):
        """Paginated/filtered events endpoint designed for 1,000+ interaction scale."""
        bf = _mgr(request)
        g = await bf.arena.log(request.match_info["id"])
        if not g:
            raise ApiError(404, "This replay is gone.")
        offset = int(request.query.get("offset", 0))
        limit = max(1, min(int(request.query.get("limit", 500)), 5000))
        kinds_raw = (request.query.get("kinds") or "").strip()
        kinds = {x.strip() for x in kinds_raw.split(",") if x.strip()} if kinds_raw else None
        agent = (request.query.get("agent") or "").strip() or None
        min_disc = float(request.query.get("min_discomfort", 0.0) or 0.0)
        items, next_off = g.query_events(offset=offset, limit=limit, kinds=kinds, agent=agent, min_discomfort=min_disc)
        return web.json_response({"events": items, "next": next_off, "total": len(g.lines), "open": g.open})

    async def post_world(request):
        bf = _mgr(request)
        w = bf.arena.watched.get(request.match_info["id"])
        b = await _body(request)
        if not w or not secrets.compare_digest(str(b.get("token")), w.token):
            raise ApiError(400, "This run is over, or that is not its token.")
        try:
            await w.step(b)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        return web.json_response({"n": w.steps})

    async def post_cleanup(request):
        bf = _mgr(request)
        body = await _body(request)
        try:
            res = await bf.arena.cleanup(str(body.get("mode") or "analyzed"), body.get("ids"))
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        return web.json_response(res)

    async def post_action(request):
        bf = _mgr(request)
        rid, what = request.match_info["id"], request.match_info["act"]
        body = await _body(request) if request.can_read_body else {}
        run = bf.arena.runs.get(rid)

        if what == "delete":
            await bf.arena.delete_run(rid)
            return web.json_response({"ok": True, "storage": bf.store.disk_usage()})

        if what == "analyze":
            g = await bf.arena.log(rid)
            if not g:
                raise ApiError(404, "This replay is gone.")
            g.meta["analyzed"] = bool(body.get("analyzed", True))
            g.save_meta()
            return web.json_response({"ok": True, "analyzed": g.meta["analyzed"]})

        if what == "compact":
            g = await bf.arena.log(rid)
            if not g:
                raise ApiError(404, "This replay is gone.")
            try:
                res = g.compact_importants(
                    discomfort_floor=float(body.get("discomfort_floor", 0.30)),
                    surprise_floor=float(body.get("surprise_floor", 1.2)),
                )
            except ValueError as e:
                raise ApiError(400, str(e)) from None
            asyncio.create_task(bf.store.save(g))
            return web.json_response({"ok": True, **res, "storage": bf.store.disk_usage()})

        if what == "sculpt":
            g = await bf.arena.log(rid)
            if not g:
                raise ApiError(404, "This replay is gone.")
            sc = await bf.arena.swm.sculpt_blindspot(
                goal=str(body.get("goal") or g.meta.get("task") or ""),
                state=str(body.get("state") or "Manual BattleField blindspot sculpt"),
                valid_action=str(body.get("valid_action") or "verify input before writing output"),
                bad_action=str(body.get("bad_action") or "skip verification"),
            )
            was = g.f is None
            if was:
                g.f = open(g.path, "a", encoding="utf-8")
            g.add("swm_sculpt", a=str(body.get("a") or "a"), **sc)
            if was:
                g.f.close()
                g.f = None
            g.save_index()
            g.save_meta()
            return web.json_response({"ok": True, **sc})

        if what == "crown":
            g = await bf.arena.log(rid)
            if not g:
                raise ApiError(404, "This replay is gone.")
            g.meta["crown"] = body.get("a")
            was = g.f is None
            if was:
                g.f = open(g.path, "a", encoding="utf-8")
            g.add("crown", a=body.get("a"))
            if was:
                g.f.close()
                g.f = None
            g.save_meta()
            asyncio.create_task(bf.store.save(g))
            return web.json_response({"ok": True})

        if rid in bf.arena.watched and what == "stop":
            await bf.arena.watched[rid].end("stopped")
            return web.json_response({"ok": True})

        if not run:
            raise ApiError(400, "This run belongs to an earlier session. You can replay & analyze it, but its live agents are gone.")
        if what == "stop":
            run.stop()
        elif what == "say":
            text = (body.get("text") or "").strip()
            if not text:
                raise ApiError(400, "Say something first.")
            if run.main and not run.main.done():
                raise ApiError(400, "It is still working. Stop it first, or wait.")
            await bf.arena.refresh()
            run.say(text, body.get("to"))
        elif what == "read":
            a = run.actors.get(body.get("a"))
            if not a:
                raise ApiError(400, "No such agent.")
            n = await run.deep([(a, body["c"], int(body["pos"]), body.get("layer"))], now=True)
            if not n:
                raise ApiError(400, "That moment is no longer in GPU memory.")
        return web.json_response({"ok": True})

    async def delete_run(request):
        bf = _mgr(request)
        await bf.arena.delete_run(request.match_info["id"])
        return web.json_response({"ok": True, "storage": bf.store.disk_usage()})

    # ---- OpenAI-compatible wire for external harnesses (DeepSeek dsh, Sakana Code)
    def _actor(request):
        bf = _mgr(request)
        k = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        return bf.arena.keys.get(k)

    async def v1_models(request):
        a = _actor(request)
        if not a:
            return web.json_response({"error": {"message": "unknown key"}}, status=401)
        return web.json_response({
            "object": "list",
            "data": [{"id": a.model, "object": "model", "owned_by": "sabha-battlefield", "context_length": _mgr(request).arena.window}],
        })

    async def _answer(request, a, body, messages, tools, frames, whole):
        params = {
            "temperature": body.get("temperature"),
            "top_p": body.get("top_p"),
            "max_tokens": body.get("max_completion_tokens") or body.get("max_tokens") or body.get("max_output_tokens"),
            "presence_penalty": body.get("presence_penalty"),
        }
        turn = asyncio.ensure_future(
            a.turn(messages, tools, params, dream={"after": "</tool_call>", "open": H.OPEN, "close": H.CLOSE, "max": 48})
        )

        def finish(got):
            return wire.parse("<think>" + got["raw"] if a.run.meta.get("thinking", True) else got["raw"], tools)

        if not body.get("stream"):
            try:
                got = await turn
            except RuntimeError as e:
                return web.json_response({"error": {"message": str(e), "type": "server_error"}}, status=400)
            return web.json_response(whole(finish(got), got))
        resp = web.StreamResponse(headers={"content-type": "text/event-stream", "cache-control": "no-cache"})
        await resp.prepare(request)
        try:
            while not turn.done():
                await asyncio.wait({turn}, timeout=5)
                if not turn.done():
                    await resp.write(b": thinking\n\n")
            try:
                got = turn.result()
            except (RuntimeError, asyncio.CancelledError) as e:
                await resp.write(b"data: " + json.dumps({"error": {"message": str(e)}}).encode() + b"\n\n")
                return resp
            for f in frames(finish(got), got):
                await resp.write(f)
        except ConnectionResetError:
            pass
        return resp

    async def v1_chat(request):
        a = _actor(request)
        if not a:
            return web.json_response({"error": {"message": "unknown key"}}, status=401)
        body = await request.json()
        messages, tools = wire.from_chat(body)
        whole = lambda p, got: wire.chat_reply(a.model, p, got["usage"], got["why"])

        def frames(p, got):
            for c in wire.chat_chunks(whole(p, got)):
                yield b"data: " + json.dumps(c).encode() + b"\n\n"
            yield b"data: [DONE]\n\n"

        return await _answer(request, a, body, messages, tools, frames, whole)

    async def v1_responses(request):
        a = _actor(request)
        if not a:
            return web.json_response({"error": {"message": "unknown key"}}, status=401)
        body = await request.json()
        messages, tools, free = wire.from_responses(body)
        evs = lambda p, got: list(wire.responses_events(a.model, p, got["usage"], got["why"], free))

        def frames(p, got):
            for e in evs(p, got):
                yield f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()

        return await _answer(request, a, body, messages, tools, frames, lambda p, got: evs(p, got)[-1]["response"])

    async def agent_ask(request):
        a = _actor(request)
        if not a:
            return web.Response(text="unknown key", status=401)
        b = await request.json()
        if not b.get("to"):
            return web.Response(text="\n".join(f"{x.name}: {x.model}" for x in a.run.actors.values() if x is not a))
        resp = web.StreamResponse(headers={"content-type": "text/plain; charset=utf-8"})
        await resp.prepare(request)
        try:
            text = await a.run.ask(a, b["to"], b.get("text") or "")
        except Exception as e:
            text = f"{b['to']} could not finish: {e}"
        await resp.write(text.encode())
        return resp

    async def agent_websearch(request):
        """Zero-key Sabha In-House v3 WebSearch endpoint for BattleField shell agents."""
        a = _actor(request)
        if not a:
            return web.json_response({"error": "unknown key"}, status=401)
        b = await request.json()
        q = str(b.get("query") or "").strip()
        if not q:
            return web.json_response({"error": "query required"}, status=400)
        hub = _hub(request)
        from ..agent_search import AgentSearch

        runner = AgentSearch(hub.cfg.data_dir, atlas_path=hub.web_research.atlas.path)
        runner.engine = hub.web_research.engine
        runner.atlas = hub.web_research.atlas
        res = await asyncio.to_thread(runner.search, q, include_web=True, include_github_atlas=True, limit=int(b.get("limit") or 6))
        atoms = res.get("atoms") or []
        a.log(
            "web", c=f"{a.id}{a.calls}", query=q, queries=[q], intent="agent_search",
            engines=res.get("engines") or [], fetched=len(atoms), dropped=0,
            elapsed_ms=res.get("elapsed_ms", 0),
            sources=[
                {"title": (x.get("title") or "")[:90], "url": x.get("url") or "", "domain": x.get("domain") or "",
                 "utility": round(float(x.get("score") or 0.8), 2), "verdict": "high_value",
                 "snippet": (x.get("snippet") or x.get("passage") or "")[:200]}
                for x in atoms[:6]
            ],
        )
        return web.json_response(res)

    r.add_get("/api/battlefield/state", get_state)
    r.add_post("/api/battlefield/runs", create_run)
    r.add_post("/api/battlefield/runs/cleanup", post_cleanup)
    r.add_get("/api/battlefield/runs/{id}/index", get_index)
    r.add_get("/api/battlefield/runs/{id}/log", get_log)
    r.add_get("/api/battlefield/runs/{id}/events", get_events)
    r.add_post("/api/battlefield/runs/{id}/world", post_world)
    r.add_post("/api/battlefield/runs/{id}/{act:say|stop|crown|read|delete|analyze|compact|sculpt}", post_action)
    r.add_delete("/api/battlefield/runs/{id}", delete_run)
    r.add_get("/api/battlefield/v1/models", v1_models)
    r.add_post("/api/battlefield/v1/chat/completions", v1_chat)
    r.add_post("/api/battlefield/v1/responses", v1_responses)
    r.add_post("/api/battlefield/agent/ask", agent_ask)
    r.add_post("/api/battlefield/agent/websearch", agent_websearch)
