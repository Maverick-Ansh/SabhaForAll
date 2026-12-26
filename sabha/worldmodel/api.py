"""Sabha Hub integration for the ADITI Core v1.0 / Shrishti World Model.

Routes (mounted by sabha/server.py):
  GET  /api/worldmodel            - status, loaded bundle, thresholds, benchmark card, recent history
  POST /api/worldmodel/load       - load a trained bundle + 3-band host tap onto a GPU/CPU device
  POST /api/worldmodel/unload     - unload the model and release VRAM
  POST /api/worldmodel/deliberate - score K candidate actions -> conformal 3-zone routing decision
  POST /api/worldmodel/sculpt     - Titans-style online Q2 blindspot sculpting with anchor distillation
  POST /api/worldmodel/workflow   - live Fleet LLM (e.g. Qwen3.5-9B) x World Model Best-of-K gated workflow

Torch and transformers are imported lazily inside load() so Sabha hubs without PyTorch start cleanly.
"""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from aiohttp import web

from ..util import ApiError, now

log = logging.getLogger("sabha.worldmodel")

_CODE_FENCE_RE = re.compile(r"```(?:python|sql)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _strip_think(text: str) -> str:
    return _THINK_RE.sub("", text or "").strip()


def _extract_action(text: str, task_type: str) -> str:
    clean = _strip_think(text)
    if task_type in ("code", "sql"):
        m = _CODE_FENCE_RE.search(clean)
        if m:
            return m.group(1).strip()
    return clean


def _pick_freest_device() -> str:
    import torch

    if not torch.cuda.is_available():
        return "cpu"
    best_idx, best_free = 0, -1
    for idx in range(torch.cuda.device_count()):
        try:
            free, _ = torch.cuda.mem_get_info(idx)
            if free > best_free:
                best_free, best_idx = free, idx
        except Exception:
            pass
    return f"cuda:{best_idx}"


class WorldModel:
    """Hub-owned manager for ADITI Core v1.0 world model lifecycle and live deliberation."""

    def __init__(self, hub):
        self.hub = hub
        self.dir = Path(hub.cfg.data_dir) / "worldmodel"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.history_path = self.dir / "history.jsonl"
        self.engine: Any = None
        self.bundle_path: str = ""
        self.device: str = ""
        self.loaded_ts: float = 0.0
        self._op_lock = asyncio.Lock()

    def _available_bundles(self) -> List[Dict[str, Any]]:
        out = []
        for p in sorted(self.dir.glob("*.pt")):
            if "latents" in p.name:
                continue
            try:
                st = p.stat()
                out.append({"name": p.name, "path": str(p), "size_mb": round(st.st_size / 1e6, 2), "mtime": st.st_mtime})
            except OSError:
                pass
        return out

    def _recent_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        if not self.history_path.is_file():
            return []
        try:
            lines = self.history_path.read_text("utf-8").splitlines()
            return [json.loads(ln) for ln in lines[-limit:] if ln.strip()]
        except Exception:
            return []

    def _append_history(self, rec: Dict[str, Any]) -> None:
        try:
            with open(self.history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass

    def status(self) -> Dict[str, Any]:
        eng = self.engine
        return {
            "loaded": eng is not None,
            "bundle_path": self.bundle_path,
            "device": self.device,
            "loaded_ts": self.loaded_ts,
            "host_model": getattr(eng, "host_model_name", ""),
            "bands": [list(b) for b in getattr(eng, "bands", [])] if eng is not None else [],
            "thresholds": (
                {"tau_low": eng.tau_low, "tau_safe": eng.tau_safe, "tau_high": eng.tau_high}
                if eng is not None else None
            ),
            "sculpt_events": getattr(eng, "sculpt_events", 0),
            "benchmark_card": getattr(eng, "benchmark_card", {}) if eng is not None else {},
            "available_bundles": self._available_bundles(),
            "recent": self._recent_history(15),
        }

    async def load(
        self,
        *,
        path: str = "",
        device: str = "",
        host_model: str = "",
        attach_tap: bool = True,
    ) -> Dict[str, Any]:
        async with self._op_lock:
            raw_path = path.strip()
            base_dir = self.dir.resolve()
            if not raw_path:
                target_path = (base_dir / "aditi_v1_prod_bundle.pt").resolve()
            else:
                cand = Path(raw_path)
                target_path = (cand if cand.is_absolute() else (base_dir / cand)).resolve()
                try:
                    target_path.relative_to(base_dir)
                except ValueError:
                    raise ApiError(403, f"world model bundle path must reside inside {base_dir}") from None
            target = str(target_path)
            if not os.path.isfile(target):
                raise ApiError(404, f"world model bundle not found: {target}")

            def _do_load():
                try:
                    from ..box import frozen_root_env
                    for k, v in frozen_root_env().items():
                        os.environ.setdefault(k, v)
                except Exception:
                    pass
                from .engine import ADITIEngine
                from .tap import MultiBandHostLLMTap

                dev = device.strip() or _pick_freest_device()
                eng = ADITIEngine.load(target, device=dev, host_tap=None)
                if attach_tap:
                    hm = host_model.strip() or eng.host_model_name
                    eng.host_tap = MultiBandHostLLMTap(model_name=hm, device=dev)
                return eng, dev

            try:
                eng, dev = await asyncio.to_thread(_do_load)
            except ImportError as e:
                raise ApiError(503, f"world model dependencies missing (torch/transformers): {e}") from None
            except Exception as e:
                raise ApiError(500, f"failed to load world model: {e}") from None

            self._drop_engine_sync()
            self.engine = eng
            self.bundle_path = target
            self.device = dev
            self.loaded_ts = now()
            self.hub.bus.emit("worldmodel.loaded", {"bundle_path": target, "device": dev, "host_model": eng.host_model_name})
            return self.status()

    def _drop_engine_sync(self) -> None:
        if self.engine is None:
            return
        try:
            if getattr(self.engine, "host_tap", None) is not None:
                self.engine.host_tap = None
            self.engine = None
            gc.collect()
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            self.engine = None

    async def unload(self) -> Dict[str, Any]:
        async with self._op_lock:
            await asyncio.to_thread(self._drop_engine_sync)
            self.bundle_path = ""
            self.device = ""
            self.loaded_ts = 0.0
            self.hub.bus.emit("worldmodel.unloaded", {})
            return {"ok": True, "loaded": False}

    async def close(self) -> None:
        await self.unload()

    async def deliberate(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if self.engine is None:
            raise ApiError(409, "world model is not loaded (POST /api/worldmodel/load first)")
        goal = str(body.get("goal") or "").strip()
        state = str(body.get("state") or "Workspace active; awaiting candidate verification.").strip()
        candidates = body.get("candidates")
        if not goal:
            raise ApiError(400, "goal is required")
        if not isinstance(candidates, list) or not candidates or not all(isinstance(c, str) and c.strip() for c in candidates):
            raise ApiError(400, "candidates must be a non-empty list of strings")
        labels = body.get("labels")
        if labels is not None and (not isinstance(labels, list) or len(labels) != len(candidates)):
            raise ApiError(400, "labels must match candidates length")

        decision = await asyncio.to_thread(self.engine.deliberate, goal, state, candidates, labels)
        out = decision.to_dict()
        rec = {
            "ts": now(),
            "kind": "deliberate",
            "goal": goal[:180],
            "n_candidates": len(candidates),
            "selected_idx": out["selected_idx"],
            "routing_zone": out["routing_zone"],
            "allowed_horizon": out["allowed_horizon"],
            "min_energy": round(out["min_energy"], 4),
            "epistemic_std": round(out["epistemic_std"], 4),
            "latency_ms": out["latency_ms"],
        }
        self._append_history(rec)
        self.hub.bus.emit("worldmodel.decision", rec)
        return out

    async def sculpt(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if self.engine is None:
            raise ApiError(409, "world model is not loaded (POST /api/worldmodel/load first)")
        goal = str(body.get("goal") or "").strip()
        state = str(body.get("state") or "Workspace active; blindspot correction.").strip()
        valid_action = str(body.get("valid_action") or "").strip()
        bad_action = str(body.get("bad_action") or "").strip()
        steps = int(body.get("steps") or 18)
        lr = float(body.get("lr") or 8e-4)
        save = bool(body.get("save", True))
        if not (goal and valid_action and bad_action):
            raise ApiError(400, "goal, valid_action, and bad_action are required")
        steps = max(1, min(steps, 60))

        async with self._op_lock:
            stats = await asyncio.to_thread(
                self.engine.online_sculpt_blindspot, goal, state, valid_action, bad_action, steps, lr
            )
            if save and self.bundle_path and hasattr(self.engine, "save"):
                await asyncio.to_thread(self.engine.save, self.bundle_path)
                stats["saved_to"] = self.bundle_path
        rec = {"ts": now(), "kind": "sculpt", "goal": goal[:180], **stats}
        self._append_history(rec)
        self.hub.bus.emit("worldmodel.sculpted", rec)
        return stats

    async def workflow(self, body: Dict[str, Any]) -> Dict[str, Any]:
        """Generate K candidate actions via Sabha's live Fleet LLM router and gate/rank via ADITI."""
        if self.engine is None:
            raise ApiError(409, "world model is not loaded (POST /api/worldmodel/load first)")
        goal = str(body.get("goal") or "").strip()
        if not goal:
            raise ApiError(400, "goal is required")
        state = str(body.get("state") or "Sabha live agentic workflow; candidate verification pending.").strip()
        task_type = str(body.get("task_type") or "code").strip().lower()
        k = max(1, min(int(body.get("k") or 4), 8))
        role = str(body.get("role") or "deep").strip()
        temperature = float(body.get("temperature") if body.get("temperature") is not None else 0.7)
        max_tokens = max(64, min(int(body.get("max_tokens") or 512), 2048))
        enable_thinking = bool(body.get("enable_thinking", False))

        default_sys = {
            "code": "Write a clean, bug-free Python function solving the task. Output ONLY Python code inside ```python```.",
            "sql": "Write a single read-only DuckDB SQL query (SELECT/WITH only). Output ONLY SQL inside ```sql```.",
            "plan": "Provide a concrete, safe, executable action step for the given state and goal.",
        }.get(task_type, "Provide a concise, correct solution.")
        sys_prompt = str(body.get("system") or default_sys)
        user_prompt = f"Goal:\n{goal}\n\nCurrent State:\n{state}"

        url = f"http://127.0.0.1:{self.hub.cfg.port}/api/fleet/v1/chat/completions"
        tok = os.environ.get("SABHA_AGENT_TOKEN") or self.hub.cfg.token
        headers = {"Content-Type": "application/json"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        async def _sample_one(idx: int) -> Tuple[str, str]:
            payload: Dict[str, Any] = {
                "model": role,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": temperature if k > 1 else 0.0,
                "top_p": 0.92,
                "max_tokens": max_tokens,
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": enable_thinking},
            }
            async with self.hub.http.post(
                url, json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=180),
            ) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    raise ApiError(resp.status, f"fleet LLM error: {data}")
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                raw = msg.get("content") or ""
                extracted = _extract_action(raw, task_type)
                return raw, extracted

        t_gen = time.perf_counter()
        samples = await asyncio.gather(*(_sample_one(i) for i in range(k)))
        gen_ms = round((time.perf_counter() - t_gen) * 1000.0, 2)

        raw_texts = [r for r, _ in samples]
        extracted = [e or r for r, e in samples]
        prefix = {
            "code": "Implement solution:\n",
            "sql": "Run DuckDB SQL:\n",
        }.get(task_type, "")
        wm_cands = [f"{prefix}{c}" if prefix else c for c in extracted]
        labels = [f"{role}_cand_{i}" for i in range(k)]

        decision = await self.deliberate({
            "goal": goal,
            "state": state,
            "candidates": wm_cands,
            "labels": labels,
        })
        sel_idx = decision["selected_idx"]
        return {
            "goal": goal,
            "task_type": task_type,
            "role": role,
            "k": k,
            "gen_latency_ms": gen_ms,
            "wm_latency_ms": decision["latency_ms"],
            "routing_zone": decision["routing_zone"],
            "allowed_horizon": decision["allowed_horizon"],
            "selected_idx": sel_idx,
            "selected_text": extracted[sel_idx] if sel_idx is not None else None,
            "candidates_text": extracted,
            "candidates_raw": raw_texts,
            "decision": decision,
        }


def add_routes(r: web.UrlDispatcher, _hub, _body) -> None:
    async def get_status(request):
        return web.json_response(_hub(request).worldmodel.status())

    async def post_load(request):
        b = await _body(request)
        return web.json_response(
            await _hub(request).worldmodel.load(
                path=str(b.get("path") or ""),
                device=str(b.get("device") or ""),
                host_model=str(b.get("host_model") or ""),
                attach_tap=bool(b.get("attach_tap", True)),
            )
        )

    async def post_unload(request):
        return web.json_response(await _hub(request).worldmodel.unload())

    async def post_deliberate(request):
        return web.json_response(await _hub(request).worldmodel.deliberate(await _body(request)))

    async def post_sculpt(request):
        return web.json_response(await _hub(request).worldmodel.sculpt(await _body(request)))

    async def post_workflow(request):
        return web.json_response(await _hub(request).worldmodel.workflow(await _body(request)))

    r.add_get("/api/worldmodel", get_status)
    r.add_post("/api/worldmodel/load", post_load)
    r.add_post("/api/worldmodel/unload", post_unload)
    r.add_post("/api/worldmodel/deliberate", post_deliberate)
    r.add_post("/api/worldmodel/sculpt", post_sculpt)
    r.add_post("/api/worldmodel/workflow", post_workflow)
