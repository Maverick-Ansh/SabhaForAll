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
            "cswm": bf.arena.cswm.summary_stats(),
            "storage": bf.store.disk_usage(),
            "runs": bf.arena.list(),
        })

    async def get_cswm(request):
        return web.json_response(_mgr(request).arena.cswm.snapshot())

    async def post_cswm_kb(request):
        bf = _mgr(request)
        b = await _body(request)
        try:
            entry = bf.arena.cswm.upsert_kb(
                layer=str(b.get("layer") or "principles"),
                key=str(b.get("key") or ""),
                rule=str(b.get("rule") or ""),
                why=str(b.get("why") or ""),
                effective_from=b.get("effective_from"),
                provenance=str(b.get("provenance") or "manual"),
            )
            return web.json_response({"ok": True, "entry": entry, "stats": bf.arena.cswm.summary_stats()})
        except ValueError as e:
            raise ApiError(400, str(e)) from None

    async def post_cswm_guard(request):
        bf = _mgr(request)
        b = await _body(request)
        try:
            g = bf.arena.cswm.add_surgical_guard(
                name=str(b.get("name") or ""),
                pattern=str(b.get("pattern") or ""),
                reason=str(b.get("reason") or "Custom surgical guard"),
                remediation=str(b.get("remediation") or ""),
                provenance=str(b.get("provenance") or "manual"),
            )
            return web.json_response({"ok": True, "guard": g, "stats": bf.arena.cswm.summary_stats()})
        except (ValueError, Exception) as e:
            raise ApiError(400, str(e)) from None

    async def post_cswm_ast_guard(request):
        bf = _mgr(request)
        b = await _body(request)
        try:
            g = bf.arena.cswm.add_ast_guard(
                name=str(b.get("name") or ""),
                code=str(b.get("code") or ""),
                reason=str(b.get("reason") or "Compiled AST semantic guard"),
                remediation=str(b.get("remediation") or ""),
                provenance=str(b.get("provenance") or "manual"),
            )
            return web.json_response({"ok": True, "guard": {k: v for k, v in g.items() if k != "code"}, "stats": bf.arena.cswm.summary_stats()})
        except (ValueError, SyntaxError, Exception) as e:
            raise ApiError(400, str(e)) from None

    async def post_cswm_test(request):
        """Live dry-run evaluator: test any bash/Python/SQL action against CSWM guards + ADITI SWM."""
        bf = _mgr(request)
        b = await _body(request)
        action = str(b.get("action") or "").strip()
        if not action:
            raise ApiError(400, "action is required")
        res = await bf.arena.swm.evaluate_action(
            goal=str(b.get("goal") or "Live BattleField SWM dry-run probe"),
            state=str(b.get("state") or "Interactive SWM tester"),
            action=action,
            label="dry_run",
            policy="gate",
        )
        return web.json_response(res)

    async def delete_cswm_kb(request):
        bf = _mgr(request)
        ok = bf.arena.cswm.delete_kb(request.match_info["layer"], request.match_info["key"])
        return web.json_response({"ok": ok, "stats": bf.arena.cswm.summary_stats()})

    async def delete_cswm_guard(request):
        bf = _mgr(request)
        ok = bf.arena.cswm.delete_guard(request.match_info["name"])
        return web.json_response({"ok": ok, "stats": bf.arena.cswm.summary_stats()})

    async def post_cswm_skill(request):
        bf = _mgr(request)
        b = await _body(request)
        try:
            sk = bf.arena.cswm.register_skill(
                name=str(b.get("name") or ""),
                description=str(b.get("description") or ""),
                preconditions=list(b.get("preconditions") or []),
                postconditions=list(b.get("postconditions") or []),
                command_template=str(b.get("command_template") or ""),
                provenance=str(b.get("provenance") or "manual"),
            )
            return web.json_response({"ok": True, "skill": sk, "stats": bf.arena.cswm.summary_stats()})
        except ValueError as e:
            raise ApiError(400, str(e)) from None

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

        if what == "consolidate":
            g = await bf.arena.log(rid)
            if not g:
                raise ApiError(404, "This replay is gone.")
            idx = g.build_index()
            raw_b = sum(len(x) for x in g.lines)
            if bool(body.get("use_llm")):
                hub = _hub(request)
                role = str(body.get("role") or "deep")
                url = f"http://127.0.0.1:{hub.cfg.port}/api/fleet/v1/chat/completions"
                tok = os.environ.get("SABHA_AGENT_TOKEN") or hub.cfg.token
                headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {tok}"} if tok else {})}
                sys_p = (
                    "You are Sabha BattleField's SWM Consolidator (NeoCognition architecture). Compress the run into JSON inside ```json``` with keys: "
                    'map_quirks ({k: rule}), kb_updates ([{layer: "facts|states|policies|principles|exceptions", key, rule, why, effective_from}]), '
                    'skills ([{name, description, preconditions, postconditions, command_template}]), ast_guards ([{name, code, reason, remediation}]).'
                )
                usr_p = (
                    f"Current SWM:\n{bf.arena.cswm.render_prompt_context(1200)}\n\n"
                    f"Run Task: {g.meta.get('task', '')}\n"
                    f"Hotspots: {json.dumps((idx.get('hotspots') or [])[:8])}\n"
                    f"SWM Events: {json.dumps((idx.get('swm_events') or [])[:8])}\n"
                    f"Interactions: {json.dumps((idx.get('interactions') or [])[-12:])}"
                )
                payload = {
                    "model": role,
                    "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}],
                    "temperature": 0.0,
                    "max_tokens": 900,
                    "stream": False,
                }
                async with bf.arena.http.post(url, json=payload, headers=headers) as resp:
                    if resp.status >= 400:
                        raise ApiError(resp.status, f"Consolidator LLM failed: {(await resp.text())[:240]}")
                    data = await resp.json()
                txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                try:
                    res = bf.arena.cswm.apply_llm_consolidation_json(rid, txt, raw_bytes=raw_b)
                except Exception as e:
                    res = bf.arena.cswm.consolidate_run_index(rid, g.meta.get("task") or "", idx, raw_bytes=raw_b)
                    res["llm_fallback_error"] = str(e)[:160]
                return web.json_response(res)
            res = bf.arena.cswm.consolidate_run_index(rid, g.meta.get("task") or "", idx, raw_bytes=raw_b)
            return web.json_response(res)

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

        async def _swm_audit_external(parsed: dict) -> None:
            """Gate/observe external harness tool calls (DeepSeek dsh, Sakana Code) through SWMBridge too."""
            swm_pol = a.run.meta.get("swm_policy", "gate")
            if swm_pol == "off" or a.run.arena.swm is None:
                return
            for call in (parsed.get("calls") or []):
                args = call.get("args")
                act_s = f"{call.get('name', 'tool')}: {json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args}"
                swm_res = await a.run.arena.swm.evaluate_action(
                    goal=a.run.meta.get("task", ""),
                    state=f"External harness={a.harness_name}, agent={a.name}, turn={a.calls}",
                    action=act_s[:1200],
                    label=str(call.get("name") or "ext_tool"),
                    token_discomfort=a.last_discomfort,
                    token_fe_z=a.last_fe_z,
                    policy=swm_pol,
                )
                a.log("swm", c=f"{a.id}{a.calls}", **swm_res)
                if swm_res["verdict"] == "blocked":
                    a.log("note", text=f"[ADITI SWM HARD BLOCK on {a.harness_name}] Blocked unsafe tool call: {act_s[:140]}", bad=True)
                    parsed["calls"] = []
                    parsed["text"] = (
                        f"[ADITI SWM HARD BLOCK · H=1 PROBE] Blocked unsafe external tool call "
                        f"(E_prod={swm_res['E_prod']}, zone={swm_res['routing_zone']}). Choose a safe step instead."
                    )
                    break

        if not body.get("stream"):
            try:
                got = await turn
            except RuntimeError as e:
                return web.json_response({"error": {"message": str(e), "type": "server_error"}}, status=400)
            p_fin = finish(got)
            await _swm_audit_external(p_fin)
            return web.json_response(whole(p_fin, got))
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
            p_fin = finish(got)
            await _swm_audit_external(p_fin)
            for f in frames(p_fin, got):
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
    r.add_get("/api/battlefield/cswm", get_cswm)
    r.add_post("/api/battlefield/cswm/kb", post_cswm_kb)
    r.add_post("/api/battlefield/cswm/guard", post_cswm_guard)
    r.add_post("/api/battlefield/cswm/ast_guard", post_cswm_ast_guard)
    r.add_post("/api/battlefield/cswm/skill", post_cswm_skill)
    r.add_post("/api/battlefield/cswm/test", post_cswm_test)
    r.add_delete("/api/battlefield/cswm/kb/{layer}/{key}", delete_cswm_kb)
    r.add_delete("/api/battlefield/cswm/guard/{name}", delete_cswm_guard)
    r.add_post("/api/battlefield/runs", create_run)
    r.add_post("/api/battlefield/runs/cleanup", post_cleanup)
    r.add_get("/api/battlefield/runs/{id}/index", get_index)
    r.add_get("/api/battlefield/runs/{id}/log", get_log)
    r.add_get("/api/battlefield/runs/{id}/events", get_events)
    r.add_post("/api/battlefield/runs/{id}/world", post_world)
    r.add_post("/api/battlefield/runs/{id}/{act:say|stop|crown|read|delete|analyze|compact|sculpt|consolidate}", post_action)
    r.add_delete("/api/battlefield/runs/{id}", delete_run)
    r.add_get("/api/battlefield/v1/models", v1_models)
    r.add_post("/api/battlefield/v1/chat/completions", v1_chat)
    r.add_post("/api/battlefield/v1/responses", v1_responses)
    r.add_post("/api/battlefield/agent/ask", agent_ask)
    r.add_post("/api/battlefield/agent/websearch", agent_websearch)
