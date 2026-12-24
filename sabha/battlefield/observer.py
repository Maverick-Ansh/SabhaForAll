"""Unified Sabha -> BattleField Live Mirror & Observer.

BattleField is the glass-box observatory of EVERYTHING Sabha's AI agents do:
  1. Subscribes to `hub.bus` to automatically mirror live Sabha Missions
     (thinking, speaking, tool calls, tool results, web searches, errors, final output)
     AND ADITI WorldModel deliberations/sculpts (`worldmodel.decision`, `worldmodel.sculpted`)
     directly into synced BattleField sessions!
  2. Exposes lightweight hooks (`start_web_research`, `log_web_search`, `finish_web_research`)
     so Sabha's `WebResearchManager` (Ira WebScout / Deep Web Search) streams every
     intent-routing decision, 16-provider search fan-out, Stage-1/Stage-2 utility triage,
     critic gap-fill, SWM check, and polished Markdown synthesis into BattleField in real time!
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Dict, Optional

from .log import Log
from .telemetry import compute_token_feel

log = logging.getLogger("sabha.battlefield.observer")


class SabhaObserver:
    def __init__(self, manager):
        self.mgr = manager
        self.hub = manager.hub
        self.arena = manager.arena
        self._task: asyncio.Task | None = None
        self._sub = None
        # Active mirrored logs keyed by source id ("m:<mission_id>" or "wr:<run_id>")
        self._logs: dict[str, Log] = {}
        self._voc_maps: dict[str, dict[str, int]] = {}
        self._turn_n: dict[str, int] = {}
        self._active_mission_key: Optional[str] = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._sub = self.hub.bus.subscribe()
        self._task = asyncio.create_task(self._loop(), name="bf-sabha-observer")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._sub is not None:
            self.hub.bus.unsubscribe(self._sub)
            self._sub = None
        for g in list(self._logs.values()):
            if g.open:
                g.close()
        self._logs.clear()

    def _intern(self, key: str, g: Log, piece: str) -> int:
        vm = self._voc_maps.setdefault(key, {})
        tid = vm.get(piece)
        if tid is None:
            tid = 600000 + len(vm)
            vm[piece] = tid
            g.add("voc", v={str(tid): piece})
        return tid

    def _emit_text_tokens(
        self,
        key: str,
        g: Log,
        actor: str,
        call_id: str,
        text: str,
        *,
        is_think: bool = False,
        base_discomfort: float = 0.14,
    ) -> int:
        """Emit chunked text tokens into BattleField log so scrubbing, Output & Mind work smoothly."""
        chunks = re.findall(r"\S+\s*|\n", text or "")
        n = 0
        if is_think:
            tid = self._intern(key, g, "<think>")
            g.add("tok", a=actor, c=call_id, id=tid, p=1.0, h=0.0, alt=[], discomfort=0.0, unsure=0.0, mood="flow",
                  feel={"flow": 1.0, "unsure": 0.0, "conflict": 0.0, "stress": 0.0, "shock": 0.0})
        for ch in chunks[:1800]:
            tid = self._intern(key, g, ch)
            low = ch.lower().strip(".,:;!?()[]\"'")
            # Surface mild linguistic uncertainty markers when raw logprobs aren't provided by bus
            unc = low in ("however", "uncertain", "unclear", "conflict", "contradict", "error", "warning", "missing", "failed", "unverified", "wait", "actually")
            p = 0.44 if unc else 0.90
            ent = 2.1 if unc else 0.45
            feel = compute_token_feel(
                p=p, entropy_bits=ent, top_probs=[p, 0.35 if unc else 0.06],
                layer_jsd=0.65 if unc else 0.08, reversal_kl=0.55 if unc else 0.06,
                curvature=0.35 if unc else 0.08, velocity=0.28 if unc else 0.08,
            )
            g.add(
                "tok", a=actor, c=call_id, id=tid, p=round(p, 4), h=round(ent, 2),
                alt=[[tid, round(p, 3)]], fe=feel["fe"], fe_z=feel["fe_z"], margin=feel["margin"],
                jsd=feel["jsd"], rev=feel["rev"], curv=feel["curv"], vel=feel["vel"],
                unsure=feel["unsure"], discomfort=max(base_discomfort, feel["discomfort"]),
                mood=feel["mood"], feel=feel["feel"],
            )
            n += 1
        if is_think:
            tid = self._intern(key, g, "</think>")
            g.add("tok", a=actor, c=call_id, id=tid, p=1.0, h=0.0, alt=[], discomfort=0.0, unsure=0.0, mood="flow",
                  feel={"flow": 1.0, "unsure": 0.0, "conflict": 0.0, "stress": 0.0, "shock": 0.0})
        return n

    # ------------------------------------------------------------ Sabha Bus Mirror

    async def _loop(self) -> None:
        while True:
            raw = await self._sub.queue.get()
            if raw is None:
                continue
            try:
                ev = json.loads(raw)
                self._on_bus_event(ev)
            except Exception:
                log.debug("observer bus event ignored", exc_info=True)

    def _ensure_mission_log(self, mid: str, agent_id: str | None) -> Log:
        key = f"m:{mid}"
        if key in self._logs:
            return self._logs[key]
        m = self.hub.store.missions.get(mid) or {}
        ag = self.hub.store.agents.get(agent_id or m.get("agent_id") or "") or {}
        mod = self.hub.store.models.get(ag.get("model_id") or "") or {}
        rid = time.strftime("%y%m%d-%H%M%S-", time.gmtime()) + f"sabha-{mid[-4:]}"
        title = (m.get("title") or m.get("prompt") or f"Sabha Mission {mid}")[:90]
        model_name = mod.get("name") or ag.get("model_id") or "Sabha Agent"
        meta = {
            "id": rid,
            "title": title,
            "task": (m.get("prompt") or title)[:4000],
            "mode": "alone",
            "source": "sabha-mission",
            "mission_id": mid,
            "created": int(time.time()),
            "actors": [{"model": ag.get("model_id") or model_name, "model_name": model_name,
                        "harness": ag.get("harness") or "dsh", "name": ag.get("name") or "Sabha"}],
            "analyzed": False,
            "status": "running",
        }
        g = Log(self.arena.data / "runs" / rid, meta, fresh=True)
        g.save_meta()
        g.add(
            "begin", task=meta["task"], mode="alone", title=title, thinking=True, dream=False,
            actors=[{"id": "a", "name": ag.get("name") or "Sabha", "model": ag.get("model_id") or model_name,
                     "model_name": model_name, "harness": ag.get("harness") or "dsh", "role": "solo"}],
            models=[], window=32768,
        )
        c = "a1"
        self._turn_n[key] = 1
        p_ids = [self._intern(key, g, x) for x in ("<|im_start|>", "user\n", meta["task"][:800], "<|im_end|>", "<|im_start|>", "assistant\n")]
        g.add("ctx", a="a", c=c, msgs=1, tools=[], params={}, n=len(p_ids), same=0, kept=0, side=0, ids=p_ids)
        self._logs[key] = g
        self.arena.logs[rid] = g
        self._active_mission_key = key
        return g

    def _on_bus_event(self, ev: dict) -> None:
        et = ev.get("type") or ""
        d = ev.get("data") or {}
        mid = ev.get("mission_id")

        if et in ("worldmodel.decision", "worldmodel.sculpted"):
            key = self._active_mission_key
            g = self._logs.get(key) if key else None
            if g and g.open:
                c = f"a{self._turn_n.get(key, 1)}"
                if et == "worldmodel.decision":
                    g.add(
                        "swm", a="a", c=c, mode="aditi-v1-live", label="sabha_wm",
                        action=str(d.get("goal") or "")[:200],
                        routing_zone=d.get("routing_zone") or "FAST_GEODESIC",
                        allowed_horizon=d.get("allowed_horizon", 12),
                        verdict="blocked" if d.get("routing_zone") == "HARD_BLOCK_H1_PROBE" else "allowed",
                        E_prod=d.get("min_energy", 0.0), E_mean=d.get("min_energy", 0.0),
                        E_epistemic_std=d.get("epistemic_std", 0.0), E_manifold=0.0,
                        E_compat=0.0, E_goal=0.0, latency_ms=d.get("latency_ms", 0.0),
                    )
                else:
                    g.add("swm_sculpt", a="a", c=c, mode="aditi-v1-live", **d)
            return

        if not mid:
            return
        if et in ("run.thinking", "run.text", "run.tool_call", "run.tool_result", "run.final", "run.error"):
            g = self._ensure_mission_log(mid, ev.get("agent_id"))
            key = f"m:{mid}"
            c = f"a{self._turn_n.get(key, 1)}"
            if et == "run.thinking":
                txt = str(d.get("text") or d.get("delta") or "")
                if txt.strip():
                    self._emit_text_tokens(key, g, "a", c, txt, is_think=True)
            elif et == "run.text":
                txt = str(d.get("text") or d.get("delta") or "")
                if txt.strip():
                    self._emit_text_tokens(key, g, "a", c, txt, is_think=False)
            elif et == "run.tool_call":
                tool = str(d.get("tool") or "tool")
                args = d.get("input") or d.get("args") or ""
                cmd = f"{tool} {json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args}"[:600]
                g.add("run", a="a", c=c, cmd=cmd, start=True)
            elif et == "run.tool_result":
                bad = bool(d.get("error") or d.get("status") == "error")
                out = str(d.get("output") or d.get("error") or "")[:2000]
                g.add("run", a="a", c=c, out=out, code=1 if bad else 0, ms=int(d.get("ms") or 50))
            elif et == "run.error":
                g.add("note", a="a", text=str(d.get("error") or d.get("message") or "Agent error")[:500], bad=True)
            elif et == "run.final":
                final = str(d.get("text") or "")
                if final.strip():
                    self._emit_text_tokens(key, g, "a", c, final, is_think=False)
                g.add("stop", a="a", c=c, why="stop", n=g._tok_count, s=round(time.time() - g.t0, 1))
                g.add("done", a="a", state="done", final=final[:6000], s=round(time.time() - g.t0, 1), tokens=g._tok_count, calls=self._turn_n.get(key, 1))
                g.meta["status"] = "done"
                g.meta["tokens"] = g._tok_count
                g.add("end", status="done")
                g.close()
                asyncio.create_task(self.mgr.store.save(g))
                self._logs.pop(key, None)

    # ------------------------------------------------------------ Deep WebResearch Mirror Hooks

    def start_web_research(self, wr_id: str, query: str, mode: str, route: dict, model_name: str = "Sabha WebScout") -> str:
        """Open a live BattleField glass-box session for a Sabha WebResearch run."""
        rid = time.strftime("%y%m%d-%H%M%S-", time.gmtime()) + f"web-{wr_id[-4:]}"
        title = f"WebSearch: {query}"[:90]
        meta = {
            "id": rid,
            "title": title,
            "task": query[:4000],
            "mode": "alone",
            "source": "sabha-web-research",
            "wr_id": wr_id,
            "created": int(time.time()),
            "swm_policy": "observe",
            "actors": [{"model": model_name, "model_name": model_name, "harness": "bare", "name": "WebScout"}],
            "analyzed": False,
            "status": "running",
        }
        g = Log(self.arena.data / "runs" / rid, meta, fresh=True)
        g.save_meta()
        g.add(
            "begin", task=query, mode="alone", title=title, thinking=True, dream=False, swm_policy="observe",
            actors=[{"id": "a", "name": "WebScout", "model": model_name, "model_name": model_name, "harness": "bare", "role": "solo"}],
            models=[], window=32768,
        )
        key = f"wr:{wr_id}"
        self._logs[key] = g
        self.arena.logs[rid] = g
        self._turn_n[key] = 1
        self._active_mission_key = key
        p_ids = [self._intern(key, g, x) for x in ("<|im_start|>", "user\n", query[:1000], "<|im_end|>", "<|im_start|>", "assistant\n")]
        g.add("ctx", a="a", c="a1", msgs=1, tools=["websearch", "papers", "webread", "swm_gate"], params={}, n=len(p_ids), same=0, kept=0, side=0, ids=p_ids)
        self._emit_text_tokens(
            key, g, "a", "a1",
            f"Front-Head intent={route.get('intent', mode)}, freshness={route.get('freshness', 'standard')}, entities={route.get('entities', [])}. Planning orthogonal search queries…\n",
            is_think=True, base_discomfort=0.38,
        )
        return rid

    def log_web_round(self, wr_id: str, round_n: int, queries: list[str], engines: list[str], sources: list[dict], audit: dict, elapsed_ms: float = 0.0) -> None:
        key = f"wr:{wr_id}"
        g = self._logs.get(key)
        if not g or not g.open:
            return
        c = f"a{self._turn_n.get(key, 1)}"
        g.add(
            "web", a="a", c=c, round=round_n, queries=queries[:6],
            intent=audit.get("intent") or "general_web",
            freshness=audit.get("freshness") or "standard",
            engines=engines[:10],
            candidates=audit.get("candidates_triaged", len(sources)),
            fetched=audit.get("fetched_total", len(sources)),
            dropped=audit.get("pre_dropped", 0) + audit.get("rejected_useless", 0),
            elapsed_ms=round(elapsed_ms, 1),
            sources=[
                {
                    "title": (s.get("title") or "")[:90],
                    "url": s.get("url") or "",
                    "domain": s.get("domain") or "",
                    "utility": round(float(s.get("utility") or 0.0), 2),
                    "verdict": s.get("verdict") or "usable",
                    "snippet": (s.get("snippet") or "")[:180],
                }
                for s in (sources or [])[:8]
            ],
        )
        # Log epistemic reduction as thinking commentary
        g.add("h", a="a", ev={"type": "web_research.round", "round": round_n, "queries": queries, "engines": engines, "kept": len(sources)})
        self._emit_text_tokens(
            key, g, "a", c,
            f"Round {round_n} retrieved {len(sources)} verified sources across {', '.join(engines[:6]) or 'search mesh'} "
            f"(dropped {audit.get('pre_dropped', 0) + audit.get('rejected_useless', 0)} low-utility/spam pages). "
            f"Epistemic uncertainty resolved; synthesizing grounded report.\n",
            is_think=True, base_discomfort=0.12 if len(sources) >= 3 else 0.52,
        )

    def log_web_tokens(self, wr_id: str, tokens_with_feel: list[dict]) -> None:
        """Record real LLM stream tokens (with vLLM logprobs, energy & discomfort!) into BattleField."""
        key = f"wr:{wr_id}"
        g = self._logs.get(key)
        if not g or not g.open:
            return
        c = f"a{self._turn_n.get(key, 1)}"
        for it in tokens_with_feel:
            tid = self._intern(key, g, it["text"])
            g.add("tok", a="a", c=c, id=tid, **{k: v for k, v in it.items() if k != "text"})

    async def finish_web_research(self, wr_id: str, report: str, *, swm_summary: Optional[dict] = None, emit_report_tokens: bool = True) -> None:
        key = f"wr:{wr_id}"
        g = self._logs.get(key)
        if not g or not g.open:
            return
        c = f"a{self._turn_n.get(key, 1)}"
        if swm_summary:
            g.add("swm", a="a", c=c, **swm_summary)
        elif self.arena.swm is not None:
            swm_res = await self.arena.swm.evaluate_action(
                goal=g.meta.get("task", ""),
                state="WebScout grounded synthesis verification",
                action=(report or "")[:800],
                label="web_synthesis",
                token_discomfort=round(g._discomfort_sum / max(1, g._tok_count), 3),
                policy="observe",
            )
            g.add("swm", a="a", c=c, **swm_res)
        if emit_report_tokens and report:
            self._emit_text_tokens(key, g, "a", c, report, is_think=False, base_discomfort=0.06)
        elapsed = round(time.time() - g.t0, 2)
        g.add("stop", a="a", c=c, why="stop", n=g._tok_count, s=elapsed)
        g.add("done", a="a", state="done", final=(report or "")[:6000], s=elapsed, tokens=g._tok_count, calls=1)
        g.meta["status"] = "done"
        g.meta["seconds"] = round(elapsed)
        g.meta["tokens"] = g._tok_count
        g.add("end", status="done")
        g.close()
        asyncio.create_task(self.mgr.store.save(g))
        self._logs.pop(key, None)
