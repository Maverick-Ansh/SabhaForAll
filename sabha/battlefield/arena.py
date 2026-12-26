"""BattleField Arena: runs, rivals, teams, SWM watchers & hybrid Glass + Sabha Fleet backend.

Can talk to:
  1. Dedicated Glass GPU engines (full white-box Jacobian Lens, residual curvature,
     cross-layer JSD, late-layer reversal, affect probes, NLA deep reads, dreams)
  2. Sabha's own Fleet LLM Router (/api/fleet/v1) with `logprobs=True, top_logprobs=5`
     so BattleField works immediately on ANY model already mounted in Sabha, computing
     token-level Helmholtz free energy, entropy, margin, discomfort & mood in real time!
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import time
import traceback
from pathlib import Path
from typing import Optional

import aiohttp

from . import harness as H
from .box import Box
from .cswm import ContinualSWMRepo
from .log import Log
from .seed import ensure_seed_runs
from .swm_bridge import SWMBridge
from .tasks import TASKS
from .telemetry import compute_token_feel

DOWN = "The model server is not answering. Check your GPU cell or Sabha Fleet models."
NAMES = "Ash Birch Cedar Elm Fir Hazel Juniper Larch Maple Oak Pine Rowan Sage Teak Willow Yew".split()


class Actor:
    def __init__(self, run: "Run", aid: str, name: str, model: str, harness: str, box: Box, role: str = "solo", model_name: str = ""):
        self.run, self.id, self.name, self.model, self.harness_name = run, aid, name, model, harness
        self.model_name = model_name or model
        self.box, self.role = box, role
        self.key = secrets.token_urlsafe(18)
        self.calls = 0
        self.tokens = 0
        self.steps = 0
        self.state = "ready"
        self.harness = H.make(harness, self)
        self.lock = asyncio.Lock()
        self.t0: Optional[float] = None
        self.final = ""
        self.last_trouble: Optional[str] = None
        self.last_discomfort: float = 0.0
        self.last_fe_z: float = 0.0

    def log(self, k, **d):
        return self.run.log.add(k, a=self.id, **d)

    def trouble(self, text):
        if text != self.last_trouble:
            self.last_trouble = text
            self.log("note", text=text, bad=True)

    def card(self):
        return {"id": self.id, "name": self.name, "model": self.model, "model_name": self.model_name, "harness": self.harness_name, "role": self.role}

    def files(self):
        for ch in self.box.changes():
            self.log("file", **ch)

    async def turn(self, messages, tools=None, params=None, dream=None, halt=None) -> dict:
        self.calls += 1
        self.steps += 1
        c = f"{self.id}{self.calls}"
        p = {k: v for k, v in (params or {}).items() if v is not None}
        info = self.run.arena.model(self.model)
        if info and info.get("backend") == "fleet":
            return await self._turn_fleet(c, messages, tools, p)
        body = {
            "model": self.model,
            "seq": f"{self.run.id}/{self.id}",
            "call": f"{self.run.id}/{c}",
            "messages": messages,
            "tools": tools or None,
            "dream": dream if self.run.meta.get("dream", True) else None,
            "thinking": self.run.meta.get("thinking", True),
            "halt": halt,
            "window": self.run.arena.window,
            **p,
        }
        reply = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(self._listen_glass(c, body, reply, len(messages), [t["function"]["name"] for t in tools or []], p))
        self.run.tasks.add(task)
        task.add_done_callback(self.run.tasks.discard)
        return await reply

    async def _turn_fleet(self, c: str, messages: list, tools: list | None, params: dict) -> dict:
        """Run a turn via Sabha's live /api/fleet/v1 with streaming + logprobs telemetry."""
        t0 = time.time()
        voc = self.run.voc
        tok_map = self.run._fleet_tok_map

        def intern(piece_txt: str) -> int:
            tid = tok_map.get(piece_txt)
            if tid is None:
                tid = 500000 + len(tok_map)
                tok_map[piece_txt] = tid
                voc[str(tid)] = piece_txt
                self.run.log.add("voc", v={str(tid): piece_txt})
            return tid

        # Render prompt summary into ctx event so Context & Story views work identically
        prompt_ids = []
        for m in messages:
            role = m.get("role", "user")
            prompt_ids.append(intern("<|im_start|>"))
            prompt_ids.append(intern(role + "\n"))
            for chunk in re.findall(r"\S+\s*|\n", str(m.get("content") or "")):
                prompt_ids.append(intern(chunk))
            prompt_ids.append(intern("<|im_end|>"))
        prompt_ids.extend([intern("<|im_start|>"), intern("assistant\n")])
        self.log("ctx", c=c, msgs=len(messages), tools=[t["function"]["name"] for t in tools or []],
                 params=params, n=len(prompt_ids), same=0, kept=0, side=0, ids=prompt_ids)

        hub = self.run.arena.hub
        url = f"http://127.0.0.1:{hub.cfg.port}/api/fleet/v1/chat/completions"
        tok = os.environ.get("SABHA_AGENT_TOKEN") or hub.cfg.token
        headers = {"Content-Type": "application/json"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        fleet_ref = self.model.removeprefix("fleet:")
        payload = {
            "model": fleet_ref,
            "messages": messages,
            "temperature": params.get("temperature", 0.6),
            "top_p": params.get("top_p", 0.95),
            "max_tokens": params.get("max_tokens", 2048),
            "stream": True,
            "logprobs": True,
            "top_logprobs": 5,
            "chat_template_kwargs": {"enable_thinking": self.run.meta.get("thinking", True)},
        }
        if tools:
            payload["tools"] = tools

        raw_out = []
        n_out = 0
        why = "stop"
        in_think = False
        try:
            async with self.run.arena.http.post(url, json=payload, headers=headers,
                                                timeout=aiohttp.ClientTimeout(total=None, sock_read=300)) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Fleet model error ({resp.status}): {(await resp.text())[:300]}")
                async for raw_line in resp.content:
                    ln = raw_line.decode("utf-8", "replace").strip()
                    if not ln.startswith("data:"):
                        continue
                    data_s = ln[5:].strip()
                    if data_s == "[DONE]":
                        break
                    try:
                        obj = json.loads(data_s)
                    except ValueError:
                        continue
                    ch = (obj.get("choices") or [{}])[0]
                    if ch.get("finish_reason"):
                        why = str(ch["finish_reason"])
                    delta = ch.get("delta") or {}
                    lp_items = ((ch.get("logprobs") or {}).get("content")) or []

                    r_piece = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    c_piece = delta.get("content") or ""
                    if r_piece:
                        if not in_think:
                            in_think = True
                            tid = intern("<think>")
                            raw_out.append("<think>")
                            self.log("tok", c=c, id=tid, p=1.0, h=0.0, alt=[], discomfort=0.0, unsure=0.0, mood="flow",
                                     feel={"flow": 1.0, "unsure": 0.0, "conflict": 0.0, "stress": 0.0, "shock": 0.0})
                        piece_txt = r_piece
                    elif c_piece:
                        if in_think:
                            in_think = False
                            tid = intern("</think>")
                            raw_out.append("</think>")
                            self.log("tok", c=c, id=tid, p=1.0, h=0.0, alt=[], discomfort=0.0, unsure=0.0, mood="flow",
                                     feel={"flow": 1.0, "unsure": 0.0, "conflict": 0.0, "stress": 0.0, "shock": 0.0})
                        piece_txt = c_piece
                    else:
                        continue

                    raw_out.append(piece_txt)
                    if lp_items:
                        for item in lp_items:
                            t_str = item.get("token") or piece_txt
                            lp_val = float(item.get("logprob") or -0.05)
                            prob = max(1e-6, min(1.0, math.exp(lp_val)))
                            tops = item.get("top_logprobs") or []
                            alts = []
                            top_ps = []
                            ent_bits = 0.0
                            for tp in tops[:5]:
                                tp_p = max(1e-6, min(1.0, math.exp(float(tp.get("logprob") or -10.0))))
                                top_ps.append(tp_p)
                                ent_bits -= tp_p * math.log2(tp_p)
                                alts.append([intern(str(tp.get("token") or "")), round(tp_p, 3)])
                            rem = max(0.0, 1.0 - sum(top_ps))
                            if rem > 1e-4:
                                ent_bits -= rem * math.log2(rem / 8.0)
                            feel = compute_token_feel(p=prob, entropy_bits=ent_bits, top_probs=top_ps)
                            self.last_discomfort = feel["discomfort"]
                            self.last_fe_z = feel["fe_z"]
                            tid = intern(t_str)
                            self.tokens += 1
                            n_out += 1
                            self.log("tok", c=c, id=tid, p=round(prob, 4), h=round(ent_bits, 2), alt=alts,
                                     fe=feel["fe"], fe_z=feel["fe_z"], margin=feel["margin"],
                                     unsure=feel["unsure"], discomfort=feel["discomfort"],
                                     mood=feel["mood"], feel=feel["feel"])
                    else:
                        # Provider didn't return logprobs; emit clean token with neutral telemetry
                        tid = intern(piece_txt)
                        self.tokens += 1
                        n_out += 1
                        self.log("tok", c=c, id=tid, p=0.85, h=0.6, alt=[[tid, 0.85]],
                                 discomfort=0.12, unsure=0.15, mood="flow",
                                 feel={"flow": 0.85, "unsure": 0.15, "conflict": 0.0, "stress": 0.05, "shock": 0.0})
        except asyncio.CancelledError:
            self.log("stop", c=c, why="cancel", n=n_out, s=round(time.time() - t0, 2))
            raise

        self.log("stop", c=c, why=why, n=n_out, s=round(time.time() - t0, 2))
        return {"raw": "".join(raw_out), "why": why, "c": c, "usage": {"in": len(prompt_ids), "out": n_out, "cached": 0}}

    async def _listen_glass(self, c, body, reply, n_msgs, tool_names, params):
        text, n_in, kept, why = "", 0, 0, "stop"
        voc = self.run.voc
        moments, said = [], 0
        try:
            async with self.run.arena.http.post(
                self.run.arena.home(self.model) + "/generate",
                json=body,
                timeout=aiohttp.ClientTimeout(total=None, sock_read=600),
            ) as r:
                if r.status != 200:
                    raise RuntimeError((await r.text())[:300])
                async for line in r.content:
                    ev = json.loads(line)
                    new = {i: s for i, s in (ev.pop("v", None) or {}).items() if i not in voc}
                    if new:
                        voc.update(new)
                        self.run.log.add("voc", v=new)
                    k = ev.pop("k")
                    if k == "ctx":
                        n_in, kept = ev["n"], ev["kept"]
                        self.log("ctx", c=c, msgs=n_msgs, tools=tool_names, params=params, **ev)
                    elif k == "tok":
                        text += piece(voc, ev["id"])
                        self.tokens += 1
                        if "discomfort" in ev:
                            self.last_discomfort = float(ev["discomfort"])
                        if "fe_z" in ev:
                            self.last_fe_z = float(ev["fe_z"])
                        if piece(voc, ev["id"]) == "</think>":
                            moments.append(n_in + said)
                        said += 1
                        self.log("tok", c=c, **ev)
                    elif k == "stop":
                        why = ev["why"]
                        self.log("stop", c=c, **ev)
                        if why == "cancel":
                            raise asyncio.CancelledError
                        if not reply.done():
                            reply.set_result({"raw": join(text), "why": why, "c": c, "usage": {"in": n_in, "out": ev["n"], "cached": kept}})
                        self.run.want_read(self, c, [n_in - 1, *moments])
                    elif k == "err":
                        raise RuntimeError(ev["msg"])
                    else:
                        self.log(k, c=c, **ev)
        except asyncio.CancelledError:
            if not reply.done():
                reply.cancel()
        except Exception as e:
            why = DOWN if isinstance(e, aiohttp.ClientConnectionError) else f"The model could not finish this turn: {e or type(e).__name__}"
            if not reply.done():
                reply.set_exception(RuntimeError(why))
                reply.exception()
            self.trouble(why)

    async def work(self, text: str, who: str = "you") -> str:
        async with self.lock:
            self.state, self.steps, self.last_trouble = "working", 0, None
            self.t0 = self.t0 or time.time()
            t = time.time()
            try:
                self.final = await self.harness.work(text)
                self.state = "done"
            except asyncio.CancelledError:
                self.state = "stopped"
                raise
            except Exception as e:
                traceback.print_exc()
                self.state, self.final = "failed", ""
                self.trouble(str(e) if isinstance(e, RuntimeError) and str(e) else f"{type(e).__name__}: {e}")
            self.files()
            self.log("done", state=self.state, final=self.final[:6000], s=round(time.time() - t, 1), tokens=self.tokens, calls=self.calls)
            return self.final


def piece(voc, i):
    v = voc.get(str(i), "")
    return v[0] if isinstance(v, list) else v


def join(text: str) -> str:
    if "\x00" not in text:
        return text
    out = b""
    for part in re.split(r"(\x00(?:[0-9a-f]{2})+)", text):
        out += bytes.fromhex(part[1:]) if part.startswith("\x00") else part.encode("utf-8")
    return out.decode("utf-8", "replace")


class Run:
    def __init__(self, arena: "Arena", rid: str, meta: dict, log: Log):
        self.arena, self.id, self.meta, self.log = arena, rid, meta, log
        self.actors: dict[str, Actor] = {}
        self.voc: dict[str, str] = {}
        self._fleet_tok_map: dict[str, int] = {}
        self.tasks: set = set()
        self.main: asyncio.Task | None = None
        self.later: set = set()
        self.reads: list = []

    def build(self):
        m = self.meta
        shared = None
        box_base = self.arena.data / "boxes"
        for n, a in enumerate(m["actors"]):
            slot = "abcdefgh"[n]
            if m["mode"] == "team":
                shared = shared or Box("a", self.id, "team", base_dir=box_base)
                box = shared
            else:
                box = Box(slot, self.id, slot, base_dir=box_base)
            role = "solo" if m["mode"] == "alone" else ("rival" if m["mode"] == "battle" else ("lead" if n == 0 else "helper"))
            self.actors[slot] = Actor(self, slot, a["name"], a["model"], a["harness"], box, role, model_name=a.get("model_name") or a["model"])
            self.arena.keys[self.actors[slot].key] = self.actors[slot]
        for box in {id(x.box): x.box for x in self.actors.values()}.values():
            box.put(m.get("files") or {})
            box.changes()

    def start(self):
        self.log.add(
            "begin",
            **{k: self.meta.get(k) for k in ("task", "mode", "check", "files", "thinking", "dream", "title", "swm_policy")},
            actors=[a.card() for a in self.actors.values()],
            models=self.arena.models,
            window=self.arena.window,
        )
        self.main = asyncio.create_task(self._go(self.meta["task"]))

    def say(self, text: str, to: str | None = None):
        self.log.reopen()
        first = next(iter(self.actors.values()))
        who = [self.actors[to]] if to in self.actors else ([first] if self.meta["mode"] == "team" else list(self.actors.values()))
        self.log.add("say", text=text, to=[a.id for a in who])
        self.main = asyncio.create_task(self._go(text, who))

    async def _go(self, text, who=None):
        self.meta["status"] = "running"
        self.log.save_meta()
        a = list(self.actors.values())
        who = who or (a[:1] if self.meta["mode"] == "team" else a)
        copy = asyncio.create_task(self.arena.store.follow(self.log))
        try:
            await asyncio.gather(*(self._one(x, text) for x in who))
            self.meta["status"] = "failed" if all(x.state == "failed" for x in who) else "done"
        except asyncio.CancelledError:
            self.meta["status"] = "stopped"
        except Exception as e:
            traceback.print_exc()
            self.meta["status"] = "stopped"
            self.log.add("note", a=who[0].id, text=f"BattleField itself failed here: {type(e).__name__}: {e}", bad=True)
        if self.tasks and self.meta["status"] != "stopped":
            await asyncio.wait(self.tasks, timeout=5)
        left = list(self.tasks)
        for t in left:
            t.cancel()
        await asyncio.gather(*left, return_exceptions=True)
        if self.log.lines:
            self.meta["seconds"] = round(json.loads(self.log.lines[-1])["t"] / 1000)
        self.meta["tokens"] = sum(x.tokens for x in a)
        for x in {id(x.box): x for x in a}.values():
            if n := x.box.sweep():
                x.log("note", text=f"The harness stopped {n} background program{'s' * (n != 1)}.")
        self.log.add("end", status=self.meta["status"], score=self.meta.get("score"))
        self.log.close()
        copy.cancel()
        t = asyncio.create_task(self._after())
        self.later.add(t)
        t.add_done_callback(self.later.discard)

    async def _after(self):
        await self.arena.store.save(self.log)
        if self.meta.get("swm_policy", "gate") != "off" and self.arena.cswm is not None:
            try:
                idx = self.log.build_index()
                raw_b = sum(len(x) for x in self.log.lines)
                res = self.arena.cswm.consolidate_run_index(self.id, self.meta.get("task") or "", idx, raw_bytes=raw_b)
                if res.get("added_kb") or res.get("added_quirks"):
                    was = self.log.f is None
                    if was:
                        self.log.f = open(self.log.path, "a", encoding="utf-8")
                    self.log.add("swm_consolidate", a="a", mode="auto", **{k: res.get(k) for k in ("added_kb", "added_quirks", "added_guards", "swm_bytes", "compression_ratio")})
                    self.log.add("note", a="a", text=f"Continual SWM consolidated +{res['added_kb']} KB rule(s), +{res['added_quirks']} map quirk(s) ({res['swm_bytes']}B compressive).")
                    if was:
                        self.log.f.close()
                        self.log.f = None
            except Exception:
                pass
        if self.reads:
            await self._late_reads()
            await self.arena.store.save(self.log)

    async def _one(self, x: Actor, text):
        await x.work(text)
        if self.meta.get("check"):
            r = await x.box.sh(self.meta["check"], timeout=60)
            ok = r["code"] == 0
            x.log("check", ok=ok, **r)
            self.meta.setdefault("score", {})[x.id] = {
                "ok": ok,
                "tokens": x.tokens,
                "calls": x.calls,
                "s": round(time.time() - (x.t0 or time.time()), 1),
            }

    def stop(self):
        if self.main and not self.main.done():
            self.main.cancel()

    def want_read(self, actor: Actor, c: str, positions: list[int]):
        info = self.arena.model(actor.model)
        if info and info.get("reader"):
            self.reads += [(actor, c, p) for p in positions if p >= 0]

    async def _late_reads(self):
        reads, self.reads = self.reads[-24:], []
        for i in range(0, len(reads), 8):
            await self.deep(reads[i : i + 8])

    async def deep(self, items, now=False) -> int:
        n = 0
        for model in {a.model for a, *_ in items}:
            mine = [it for it in items if it[0].model == model]
            body = {
                "model": model,
                "now": now,
                "items": [
                    {
                        "call": f"{self.id}/{it[1]}",
                        "pos": it[2],
                        "a": it[0].id,
                        "c": it[1],
                        **({"layer": it[3]} if len(it) > 3 and it[3] else {}),
                    }
                    for it in mine
                ],
            }
            try:
                async with self.arena.http.post(
                    self.arena.home(model) + "/read", json=body, timeout=aiohttp.ClientTimeout(total=600)
                ) as r:
                    async for line in r.content:
                        ev = json.loads(line)
                        if ev.get("k") == "deep":
                            was = self.log.f is None
                            if was:
                                self.log.f = open(self.log.path, "a", encoding="utf-8")
                            self.log.add("deep", a=ev["a"], c=ev["c"], pos=ev["pos"], layer=ev["layer"], text=ev["text"])
                            if was:
                                self.log.f.close()
                                self.log.f = None
                            n += 1
            except Exception as e:
                print("BattleField deep read failed:", e, flush=True)
        return n

    async def ask(self, lead: Actor, to: str, text: str) -> str:
        helpers = {a.name.lower(): a for a in self.actors.values() if a is not lead}
        if lead.role != "lead":
            return "Only the lead can hand out work. Finish your own part and reply."
        if to.lower() not in helpers:
            return f"There is no {to}. You can ask: {', '.join(a.name for a in helpers.values())}"
        h = helpers[to.lower()]
        lead.log("ask", to=h.id, text=text)
        got = await h.work(text, who=lead.name)
        h.log("answer", to=lead.id, text=got[:6000])
        return got or "(no answer)"


class Watch:
    KEEP = ("expect", "see", "bits", "mind", "score", "dream", "E_prod", "E_manifold", "discomfort", "routing_zone")

    def __init__(self, arena: "Arena", rid: str, meta: dict, log: Log):
        self.arena, self.id, self.meta, self.log, self.token, self.steps = (
            arena,
            rid,
            meta,
            log,
            secrets.token_urlsafe(18),
            0,
        )
        log.save_meta()
        log.add(
            "begin",
            task=meta["task"],
            mode="world",
            title=meta["title"],
            models=[],
            actors=[{**a, "id": "a", "role": "solo"} for a in meta["actors"]],
        )
        self.copy = asyncio.create_task(arena.store.follow(log))

    async def step(self, b: dict):
        if not self.log.open:
            raise ValueError("This run is over.")
        if b.get("expect") or b.get("see") or b.get("E_prod") is not None:
            self.steps += 1
            d = {k: b[k] for k in self.KEEP if b.get(k) is not None}
            if len(json.dumps(d)) > 200_000:
                raise ValueError("A step can be at most 200 kB.")
            self.log.add("world", a="a", n=self.steps, **d)
        if b.get("note"):
            self.log.add("note", a="a", text=str(b["note"])[:2000])
        if b.get("end"):
            await self.end("done")

    async def end(self, status):
        if self.log.lines:
            self.meta["seconds"] = round(json.loads(self.log.lines[-1])["t"] / 1000)
        self.meta["status"] = status
        self.log.add("end", status=status)
        self.log.close()
        self.copy.cancel()
        self.arena.watched.pop(self.id, None)
        self.arena.store.soon(self.arena.store.save(self.log))


class Arena:
    def __init__(self, hub, data: Path, engine_urls: str, engine_key: str, store, window: int = 32768):
        self.hub = hub
        self.data = data
        self.engines = [u.strip() for u in (engine_urls or "").split(",") if u.strip()]
        self.store = store
        self.window = window
        self.url = f"http://127.0.0.1:{hub.cfg.port}"
        self.homes: dict[str, str] = {}
        self.down: set[str] = set()
        self.engine_key = engine_key
        self.runs: dict[str, Run] = {}
        self.logs: dict[str, Log] = {}
        self.watched: dict[str, Watch] = {}
        self.keys: dict[str, Actor] = {}
        self.models: list[dict] = []
        self.http: aiohttp.ClientSession | None = None
        self.cswm = ContinualSWMRepo(self.data / "swm_repo")
        self.swm = SWMBridge(hub, cswm=self.cswm)
        # Seed demo forensic sessions ONLY in demo mode (keeps real sessions decluttered from day 1!)
        if getattr(hub.cfg, "demo", False):
            ensure_seed_runs(self.data / "runs", self.store.gone)

    async def open(self):
        self.http = aiohttp.ClientSession(headers={"x-key": self.engine_key}, read_bufsize=1 << 22)

    async def close(self):
        for r in list(self.runs.values()):
            r.stop()
        if self.http is not None:
            await self.http.close()
            self.http = None

    def model(self, name):
        return next((m for m in self.models if m["id"] == name), None)

    def home(self, model: str) -> str:
        return self.homes.get(model, self.engines[0] if self.engines else "")

    async def refresh(self):
        glass_models: list[dict] = []
        names: list[str] = []
        mem = [0.0, 0.0]
        bad: list[str] = []
        if self.engines and self.http is not None:
            async def one(url):
                async with self.http.get(url + "/models", timeout=aiohttp.ClientTimeout(total=2.5)) as r:
                    return await r.json()

            got = await asyncio.gather(*(one(u) for u in self.engines), return_exceptions=True)
            up = [(u, g) for u, g in zip(self.engines, got) if isinstance(g, dict)]
            bad = [str(g) or type(g).__name__ for g in got if not isinstance(g, dict)]
            if up:
                glass_models = sorted((m for _, g in up for m in g["models"]), key=lambda m: -m.get("speed", 0))
                self.homes = {m["id"]: u for u, g in up for m in g["models"]}
                names = [g["gpu"] for _, g in up if g.get("gpu")]
                mem = [round(sum(g["mem"][i] for _, g in up if g.get("mem")), 1) for i in (0, 1)]
            self.down = {u for u, g in zip(self.engines, got) if isinstance(g, aiohttp.ClientConnectionError)}

        # Also expose Sabha's ready Fleet models so BattleField works immediately without a separate Glass process!
        fleet_models: list[dict] = []
        for m in self.hub.store.models.values():
            if m.get("kind") != "mock" and m.get("status") == "ready" and m.get("base_url"):
                mid = f"fleet:{m['id']}"
                fleet_models.append({
                    "id": mid,
                    "label": f"{m.get('name') or m['id']} (Sabha Fleet)",
                    "lens": "logprobs + energy",
                    "layers": [],
                    "depth": 0,
                    "k": 5,
                    "reader": None,
                    "read_layers": [],
                    "busy": 0,
                    "rate": 0.0,
                    "speed": 0.0,
                    "backend": "fleet",
                })

        self.models = glass_models + fleet_models
        return {
            "gpu": (f"{len(names)}x " if len(names) > 1 else "") + names[0] if names else None,
            "mem": mem if names else None,
            "error": "; ".join(bad) if (bad and not fleet_models) else None,
            "glass_online": bool(glass_models),
            "fleet_online": len(fleet_models),
        }

    def create(self, body: dict) -> Run:
        mode = body.get("mode") if body.get("mode") in ("alone", "battle", "team") else "alone"
        ready = TASKS.get(body.get("ready") or "")
        task = (ready["task"] if ready else (body.get("task") or "")).strip()
        if not task:
            raise ValueError("Give it a task first.")
        who = body.get("actors") or []
        if not who and self.models:
            who = [{"model": self.models[0]["id"], "harness": "bare"}]
        if mode == "alone":
            who = who[:1]
        if mode != "alone" and len(who) < 2:
            raise ValueError("Add at least one more agent.")
        if not who:
            raise ValueError("No live Glass or Sabha Fleet model is ready yet. Load a model in Sabha or start the Glass engine.")
        actors = []
        for n, w in enumerate(who[:6]):
            m_info = self.model(w.get("model"))
            if not m_info:
                raise ValueError(f"{w.get('model')} is not loaded.")
            if m_info.get("backend") != "fleet" and self.home(w["model"]) in self.down:
                raise ValueError(DOWN)
            if w.get("harness") not in H.KINDS:
                raise ValueError(f"Unknown harness {w.get('harness')}.")
            actors.append({
                "model": w["model"],
                "model_name": m_info.get("label") or w["model"],
                "harness": w["harness"],
                "name": NAMES[n],
            })
        rid = time.strftime("%y%m%d-%H%M%S-", time.gmtime()) + secrets.token_hex(2)
        title = (ready["title"] if ready else re.sub(r"\s+", " ", task))[:90]
        swm_policy = body.get("swm_policy") if body.get("swm_policy") in ("gate", "observe", "off") else "gate"
        meta = {
            "id": rid,
            "title": title,
            "task": task,
            "mode": mode,
            "created": int(time.time()),
            "actors": actors,
            "check": ready["check"] if ready else (body.get("check") or "").strip() or None,
            "files": ready.get("files") if ready else None,
            "ready": body.get("ready") if ready else None,
            "thinking": body.get("thinking", True),
            "dream": body.get("dream", True),
            "swm_policy": swm_policy,
            "auto_sculpt": bool(body.get("auto_sculpt", True)),
            "persistent": bool(body.get("persistent", False)),
            "analyzed": False,
            "status": "running",
        }
        log = Log(self.data / "runs" / rid, meta)
        run = Run(self, rid, meta, log)
        run.build()
        self.runs[rid], self.logs[rid] = run, log
        log.save_meta()
        run.start()
        return run

    def watch(self, body: dict) -> Watch:
        rid = time.strftime("%y%m%d-%H%M%S-", time.gmtime()) + secrets.token_hex(2)
        title = str(body.get("title") or "A world model")[:90]
        meta = {
            "id": rid,
            "title": title,
            "task": str(body.get("task") or title)[:4000],
            "mode": "world",
            "created": int(time.time()),
            "analyzed": False,
            "actors": [{"model": str(body.get("model") or "ADITI SWM")[:80], "harness": "world", "name": title}],
            "status": "running",
        }
        w = Watch(self, rid, meta, Log(self.data / "runs" / rid, meta))
        self.watched[rid], self.logs[rid] = w, w.log
        return w

    async def log(self, rid: str) -> Log | None:
        if rid in self.logs:
            return self.logs[rid]
        if not re.fullmatch(r"[\w-]+", rid):
            return None
        folder = self.data / "runs" / rid
        if not (folder / "log.jsonl").exists() and not (folder / "log.jsonl.gz").exists():
            if not await self.store.fetch(rid):
                return None
        if not (folder / "meta.json").exists():
            return None
        g = Log.load(folder)
        self.logs[rid] = g
        return g

    def list(self) -> list[dict]:
        out = []
        for p in (self.data / "runs").glob("*/meta.json"):
            try:
                m = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if m["id"] in self.runs:
                m = self.runs[m["id"]].meta
            elif m["id"] in self.watched:
                m = self.watched[m["id"]].meta
            elif m.get("status") == "running":
                m["status"] = "stopped"
            out.append(
                {
                    k: m.get(k)
                    for k in (
                        "id", "title", "mode", "created", "actors", "status",
                        "score", "seconds", "tokens", "crown", "analyzed",
                        "seed", "compacted", "swm_policy", "stats",
                    )
                }
                | {"alive": m["id"] in self.runs}
            )
        return sorted(out, key=lambda m: (0 if m.get("status") == "running" else 1, -(m.get("created") or 0), m["id"]))

    async def delete_run(self, rid: str) -> bool:
        self.store.delete(rid)
        if rid in self.watched:
            await self.watched[rid].end("stopped")
        run = self.runs.pop(rid, None)
        if run:
            run.stop()
        self.logs.pop(rid, None)
        return True

    async def cleanup(self, mode: str, ids: list[str] | None = None) -> dict:
        runs = self.list()
        targets: list[str] = []
        if mode == "selected":
            targets = [r for r in (ids or []) if re.fullmatch(r"[\w-]+", str(r))]
        elif mode == "analyzed":
            targets = [r["id"] for r in runs if r.get("analyzed") and r.get("status") != "running"]
        elif mode == "finished":
            targets = [r["id"] for r in runs if r.get("status") != "running"]
        elif mode == "seeds":
            targets = [r["id"] for r in runs if r.get("seed")]
        else:
            raise ValueError(f"Unknown cleanup mode: {mode}")
        for rid in targets:
            if rid in self.watched:
                await self.watched[rid].end("stopped")
            run = self.runs.pop(rid, None)
            if run:
                run.stop()
            self.logs.pop(rid, None)
        removed = self.store.delete_many(targets)
        return {"removed": removed, "ids": targets, "storage": self.store.disk_usage()}
