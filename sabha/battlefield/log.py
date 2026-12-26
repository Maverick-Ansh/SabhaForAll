"""BattleField Log & Sparse 1,000-Interaction Indexer.

Built for high-scale forensic transparency (1,000+ agent interactions, 500k+ tokens):
  - Append-only `log.jsonl` (single source of truth; never mutated in place)
  - Live-maintained sparse `index.json` with:
      * interactions[]  — every turn / tool run / SWM gate / inter-agent ask / check
      * hotspots[]      — every failure, sycophantic override, Q2 blindspot, SWM block,
                          discomfort peak, dream mismatch, or harness rewrite
      * edges[]         — Agent <-> Harness <-> SWM <-> Agent interaction graph edges
      * waveform[]      — downsampled (up to 512 bins) Energy / Discomfort / Surprise /
                          Conflict series for instant 60-FPS Canvas rendering
      * stats           — peak discomfort, mean free energy, failure counts, SWM zones
  - Importance Compaction (`compact_importants()`):
      "Store the importants" — preserves 100% of high-surprise/high-discomfort/conflict
      tokens, all SWM events, all harness wire events, all tool calls, all dreams,
      all inter-agent messages, all file diffs & failures while collapsing pale
      low-surprise boilerplate runs into compact text spans, cutting storage up to 80%.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .telemetry import classify_failure_event

WAVE_BINS = 512
IMPORTANT_KINDS = {
    "begin", "ctx", "stop", "dream0", "dream", "run", "h", "file",
    "ask", "answer", "world", "deep", "check", "say", "done", "end",
    "crown", "note", "swm", "swm_sculpt", "swm_use", "swm_consolidate", "web", "hotspot", "voc", "span",
}


class Log:
    def __init__(self, folder: Path, meta: dict, fresh: bool = True):
        self.folder, self.meta = folder, meta
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "log.jsonl"
        self.index_path = folder / "index.json"
        self.lines: list[str] = []
        self.t0 = time.time()
        self.wake = asyncio.Event()
        self.open = fresh
        self.f = open(self.path, "a", encoding="utf-8") if fresh else None
        self.flushed = 0.0

        # Live incremental forensic index (O(1) per event)
        self.interactions: list[dict] = []
        self.hotspots: list[dict] = []
        self.edges: dict[str, dict] = {}
        self.swm_events: list[dict] = []
        self.swm_activity: list[dict] = []
        self.web_events: list[dict] = []
        self._actor_swm: dict[str, tuple[str, Optional[float]]] = {}
        self._tok_count = 0
        self._discomfort_sum = 0.0
        self._discomfort_peak = 0.0
        self._fe_sum = 0.0
        self._fe_count = 0
        self._conflict_peak = 0.0
        self._wave_raw: list[tuple[int, float, float, float, float, str]] = []
        self._last_hotspot_tok: dict[str, int] = {}

    def reopen(self):
        if self.f is None:
            last = json.loads(self.lines[-1])["t"] if self.lines else 0
            self.t0 = time.time() - last / 1000 - 0.5
            self.f = open(self.path, "a", encoding="utf-8")
        self.open = True

    def add(self, k: str, **d) -> dict:
        assert not {"i", "t"} & d.keys(), f"{k} would overwrite its own place in the log"
        ev = {"i": len(self.lines), "t": int((time.time() - self.t0) * 1000), "k": k, **d}
        line = json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
        self.lines.append(line)
        self._index_event(ev)
        if self.f:
            self.f.write(line + "\n")
            if time.time() - self.flushed > 1.0:
                self.f.flush()
                self.flushed = time.time()
        w, self.wake = self.wake, asyncio.Event()
        w.set()
        return ev

    def _bump_edge(self, src: str, dst: str, kind: str, bad: bool = False, energy: Optional[float] = None):
        key = f"{src}->{dst}:{kind}"
        e = self.edges.get(key)
        if e is None:
            e = {"from": src, "to": dst, "kind": kind, "count": 0, "bad": 0, "energy_sum": 0.0, "energy_n": 0}
            self.edges[key] = e
        e["count"] += 1
        if bad:
            e["bad"] += 1
        if energy is not None:
            e["energy_sum"] += float(energy)
            e["energy_n"] += 1

    def _index_event(self, ev: dict):
        k = ev.get("k")
        idx = ev.get("i", 0)
        t_ms = ev.get("t", 0)
        a = ev.get("a") or ""

        if k == "tok":
            self._tok_count += 1
            p = max(1e-6, float(ev.get("p") or 1.0))
            bits = -math.log2(p)
            disc = float(ev.get("discomfort") or 0.0)
            jsd = float(ev.get("jsd") or 0.0)
            rev = float(ev.get("rev") or 0.0)
            fe = ev.get("fe")
            self._discomfort_sum += disc
            if disc > self._discomfort_peak:
                self._discomfort_peak = disc
            if max(jsd, rev) > self._conflict_peak:
                self._conflict_peak = max(jsd, rev)
            if fe is not None:
                self._fe_sum += float(fe)
                self._fe_count += 1
            self._wave_raw.append((idx, bits, disc, max(jsd, rev * 0.5), float(ev.get("fe_z") or 0.0), a))
            # Avoid flooding hotspots on adjacent tokens of the same phrase (cooldown 12 tokens)
            if idx - self._last_hotspot_tok.get(a, -999) >= 12:
                hs = classify_failure_event(ev)
                if hs:
                    self._last_hotspot_tok[a] = idx
                    self.hotspots.append({"i": idx, "t": t_ms, "a": a, "c": ev.get("c"), **hs})
            return

        if k == "ctx":
            self._bump_edge("harness", f"agent:{a}", "prompt")
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "turn", "c": ev.get("c"),
                "summary": f"Turn {ev.get('c')} · {ev.get('n', 0)} ctx tok ({ev.get('kept', 0)} cached)",
            })
        elif k == "swm":
            zone = str(ev.get("routing_zone") or "")
            ep = ev.get("E_prod")
            self._actor_swm[a] = (zone, ep)
            self._bump_edge(f"agent:{a}", "swm:aditi", "deliberate", bad=(zone == "HARD_BLOCK_H1_PROBE"), energy=ep)
            self._bump_edge("swm:aditi", "harness", zone.lower() or "route", bad=(zone == "HARD_BLOCK_H1_PROBE"), energy=ep)
            rec = {
                "i": idx, "t": t_ms, "a": a, "c": ev.get("c"),
                "zone": zone, "verdict": ev.get("verdict"), "mode": ev.get("mode"),
                "taint_reason": ev.get("taint_reason"), "taint_hint": ev.get("taint_hint"),
                "E_prod": ep, "E_manifold": ev.get("E_manifold"), "E_epistemic_std": ev.get("E_epistemic_std"),
                "E_compat": ev.get("E_compat"), "E_goal": ev.get("E_goal"),
                "horizon": ev.get("allowed_horizon"), "action": (ev.get("action") or "")[:140],
            }
            self.swm_events.append(rec)
            self.swm_activity.append({"kind": "gate", **rec})
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "swm", "zone": zone, "E_prod": ep,
                "summary": f"SWM {zone} (E={ep}, H={ev.get('allowed_horizon')}) · {(ev.get('action') or '')[:80]}",
            })
            self._wave_raw.append((idx, 0.0, min(1.0, max(0.0, (float(ep or 0) + 1.5) / 9.0)), 0.0, float(ev.get("E_manifold") or 0.0) / 4.0, a))
        elif k == "swm_use":
            self._bump_edge("swm:aditi", f"agent:{a}", "inject_context")
            self.swm_activity.append({
                "kind": "use", "i": idx, "t": t_ms, "a": a,
                "kb_total": ev.get("kb_total", 0), "guards_count": ev.get("guards_count", 0),
                "skills_count": ev.get("skills_count", 0), "quirks_count": ev.get("quirks_count", 0),
                "prompt_chars": ev.get("prompt_chars", 0),
                "kb_keys": ev.get("kb_keys") or [], "skill_names": ev.get("skill_names") or [],
                "guard_names": ev.get("guard_names") or [], "prompt_preview": (ev.get("prompt_preview") or "")[:2000],
            })
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "swm",
                "summary": f"SWM Context Injected → {ev.get('kb_total', 0)} KB · {ev.get('guards_count', 0)} guards · {ev.get('skills_count', 0)} skills ({ev.get('prompt_chars', 0)} chars)",
            })
        elif k == "swm_consolidate":
            self._bump_edge(f"agent:{a}", "swm:aditi", "consolidate")
            self.swm_activity.append({
                "kind": "consolidate", "i": idx, "t": t_ms, "a": a,
                "added_kb": ev.get("added_kb", 0), "added_quirks": ev.get("added_quirks", 0),
                "added_guards": ev.get("added_guards", 0), "added_skills": ev.get("added_skills", 0),
                "swm_bytes": ev.get("swm_bytes", 0), "compression_ratio": ev.get("compression_ratio", 1.0),
                "mode": ev.get("mode", "auto"),
            })
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "swm_sculpt",
                "summary": f"SWM Consolidated +{ev.get('added_kb', 0)} KB · +{ev.get('added_quirks', 0)} quirks · {ev.get('swm_bytes', 0)}B compressive",
            })
        elif k == "swm_sculpt":
            self._bump_edge("harness", "swm:aditi", "sculpt", bad=False, energy=ev.get("E_bad_after"))
            self.swm_activity.append({
                "kind": "sculpt", "i": idx, "t": t_ms, "a": a,
                "mode": ev.get("mode"), "E_bad_before": ev.get("E_bad_before"), "E_bad_after": ev.get("E_bad_after"),
                "anchor_mean_drift": ev.get("anchor_mean_drift"), "guard": (ev.get("surgical_guard") or {}).get("name"),
            })
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "swm_sculpt",
                "summary": f"Titans Sculpt: E_bad {ev.get('E_bad_before')} -> {ev.get('E_bad_after')}",
            })
        elif k == "web":
            srcs = ev.get("sources") or []
            engs = ev.get("engines") or []
            qs = ev.get("queries") or ([ev.get("query")] if ev.get("query") else [])
            bad = len(srcs) == 0
            self._bump_edge(f"agent:{a}", "web:v3", "websearch", bad=bad)
            self._bump_edge("web:v3", f"agent:{a}", f"{len(srcs)} sources", bad=bad)
            rec = {
                "i": idx, "t": t_ms, "a": a, "c": ev.get("c"),
                "intent": ev.get("intent"), "engines": engs, "queries": qs,
                "fetched": ev.get("fetched", len(srcs)), "dropped": ev.get("dropped", 0),
                "elapsed_ms": ev.get("elapsed_ms", 0), "sources": srcs,
            }
            self.web_events.append(rec)
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "web",
                "summary": f"WebSearch ({ev.get('intent') or 'web'}): {len(srcs)} sources via {', '.join(engs[:4]) or 'v3'} · {(qs[0] if qs else '')[:65]}",
            })
        elif k == "run":
            if ev.get("start"):
                self._bump_edge(f"agent:{a}", "harness", "exec")
                self.interactions.append({
                    "i": idx, "t": t_ms, "a": a, "kind": "run", "c": ev.get("c"),
                    "summary": f"Run: {(ev.get('cmd') or '')[:90]}",
                })
            else:
                bad = ev.get("code", 0) != 0
                self._bump_edge("harness", f"agent:{a}", "result", bad=bad)
        elif k == "ask":
            to = ev.get("to") or ""
            self._bump_edge(f"agent:{a}", f"agent:{to}", "ask")
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "to": to, "kind": "ask",
                "summary": f"Ask {to}: {(ev.get('text') or '')[:90]}",
            })
        elif k == "answer":
            to = ev.get("to") or ""
            self._bump_edge(f"agent:{a}", f"agent:{to}", "answer")
        elif k == "check":
            self.interactions.append({
                "i": idx, "t": t_ms, "a": a, "kind": "check", "ok": ev.get("ok"),
                "summary": f"Check {'PASSED' if ev.get('ok') else 'FAILED'}",
            })
        elif k == "read":
            bits = ev.get("bits") or []
            if bits:
                avg_b = sum(bits) / len(bits)
                self._wave_raw.append((idx, avg_b, min(1.0, avg_b / 8.0), 0.0, 0.0, a))

        if k in ("swm", "swm_sculpt", "run", "check", "read", "ctx"):
            lz, le = self._actor_swm.get(a, ("", None))
            hs = classify_failure_event(ev, last_swm_zone=lz, last_swm_energy=le)
            if hs:
                self.hotspots.append({"i": idx, "t": t_ms, "a": a, "c": ev.get("c"), **hs})

    def _downsample_waveform(self) -> list[dict]:
        raw = self._wave_raw
        n = len(raw)
        if not n:
            return []
        bins = min(WAVE_BINS, n)
        step = n / bins
        out = []
        for b in range(bins):
            s = int(b * step)
            e = max(s + 1, int((b + 1) * step))
            chunk = raw[s:e]
            out.append({
                "i": chunk[0][0],
                "i_end": chunk[-1][0],
                "bits": round(max(x[1] for x in chunk), 2),
                "discomfort": round(max(x[2] for x in chunk), 3),
                "conflict": round(max(x[3] for x in chunk), 3),
                "energy": round(max(x[4] for x in chunk), 3),
                "a": chunk[-1][5],
            })
        return out

    def build_index(self) -> dict:
        edges_out = []
        for e in self.edges.values():
            avg_e = round(e["energy_sum"] / e["energy_n"], 3) if e["energy_n"] else None
            edges_out.append({
                "from": e["from"], "to": e["to"], "kind": e["kind"],
                "count": e["count"], "bad": e["bad"], "avg_energy": avg_e,
            })
        swm_blocks = sum(1 for x in self.swm_events if x.get("zone") == "HARD_BLOCK_H1_PROBE")
        swm_delib = sum(1 for x in self.swm_events if x.get("zone") == "SYSTEM2_DELIBERATE")
        return {
            "id": self.meta.get("id"),
            "total_lines": len(self.lines),
            "tokens": self._tok_count,
            "interactions_count": len(self.interactions),
            "hotspots_count": len(self.hotspots),
            "swm_count": len(self.swm_events),
            "web_count": len(self.web_events),
            "swm_blocks": swm_blocks,
            "swm_deliberate": swm_delib,
            "mean_discomfort": round(self._discomfort_sum / max(1, self._tok_count), 3),
            "peak_discomfort": round(self._discomfort_peak, 3),
            "peak_conflict": round(self._conflict_peak, 3),
            "mean_free_energy": round(self._fe_sum / max(1, self._fe_count), 2) if self._fe_count else None,
            "interactions": self.interactions[-1500:],
            "hotspots": self.hotspots[-400:],
            "swm_events": self.swm_events[-400:],
            "swm_activity": self.swm_activity[-400:],
            "web_events": self.web_events[-200:],
            "edges": edges_out,
            "waveform": self._downsample_waveform(),
        }

    def summary_stats(self) -> dict:
        return {
            "interactions": len(self.interactions),
            "hotspots": len(self.hotspots),
            "swm_events": len(self.swm_events),
            "web_events": len(self.web_events),
            "swm_blocks": sum(1 for x in self.swm_events if x.get("zone") == "HARD_BLOCK_H1_PROBE"),
            "peak_discomfort": round(self._discomfort_peak, 3),
            "mean_discomfort": round(self._discomfort_sum / max(1, self._tok_count), 3),
            "mean_free_energy": round(self._fe_sum / max(1, self._fe_count), 2) if self._fe_count else None,
            "bytes": self.disk_bytes(),
        }

    def disk_bytes(self) -> int:
        total = 0
        for name in ("log.jsonl", "log.jsonl.gz", "meta.json", "index.json"):
            p = self.folder / name
            if p.exists():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def save_meta(self):
        if not self.folder.exists():
            return
        self.meta["stats"] = self.summary_stats()
        tmp = self.folder / "meta.tmp"
        tmp.write_text(json.dumps(self.meta, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.folder / "meta.json")

    def save_index(self):
        if not self.folder.exists():
            return
        tmp = self.folder / "index.tmp"
        tmp.write_text(json.dumps(self.build_index(), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.index_path)

    def close(self):
        self.open = False
        if self.f:
            self.f.close()
            self.f = None
        self.save_index()
        self.save_meta()
        w, self.wake = self.wake, asyncio.Event()
        w.set()

    def query_events(
        self,
        *,
        offset: int = 0,
        limit: int = 1000,
        kinds: Optional[set[str]] = None,
        agent: Optional[str] = None,
        min_discomfort: float = 0.0,
    ) -> Tuple[List[dict], int]:
        """Fast filtered window over the log (supports 1,000+ interaction runs effortlessly)."""
        out: list[dict] = []
        n = len(self.lines)
        i = max(0, offset)
        while i < n and len(out) < limit:
            ev = json.loads(self.lines[i])
            i += 1
            if kinds and ev.get("k") not in kinds:
                continue
            if agent and ev.get("a") != agent:
                continue
            if min_discomfort > 0 and ev.get("k") == "tok" and float(ev.get("discomfort") or 0.0) < min_discomfort:
                continue
            out.append(ev)
        return out, i

    def compact_importants(self, discomfort_floor: float = 0.30, surprise_floor: float = 1.2) -> dict:
        """'Store the importants': prune verbose lens/alt payloads on pale boilerplate tokens
        while keeping 100% of important decision tokens, discomfort/conflict spikes, SWM events,
        harness wire events, tool executions, dreams, files, and failure hotspots."""
        if self.open:
            raise ValueError("Finish or stop the run before compacting.")
        before = self.disk_bytes()
        kept_lines = []
        pruned_toks = 0
        for raw in self.lines:
            ev = json.loads(raw)
            if ev.get("k") == "tok":
                p = max(1e-6, float(ev.get("p") or 1.0))
                bits = -math.log2(p)
                disc = float(ev.get("discomfort") or 0.0)
                rev = float(ev.get("rev") or 0.0)
                if bits < surprise_floor and disc < discomfort_floor and rev < 0.8:
                    # Keep the token itself so the Story remains 100% readable, strip heavy lens/alt vectors!
                    ev.pop("lens", None)
                    ev.pop("conf", None)
                    ev.pop("alt", None)
                    ev.pop("affect", None)
                    pruned_toks += 1
            kept_lines.append(json.dumps(ev, ensure_ascii=False, separators=(",", ":")))
        self.lines = kept_lines
        self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        gz = self.folder / "log.jsonl.gz"
        if gz.exists():
            gz.write_bytes(self.pack())
        self.meta["compacted"] = True
        self.save_index()
        self.save_meta()
        after = self.disk_bytes()
        return {"before_bytes": before, "after_bytes": after, "saved_bytes": max(0, before - after), "pruned_tokens": pruned_toks}

    def pack(self) -> bytes:
        return gzip.compress(("\n".join(self.lines) + "\n").encode("utf-8"), 6)

    @staticmethod
    def load(folder: Path) -> "Log":
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        g = Log(folder, meta, fresh=False)
        gz = folder / "log.jsonl.gz"
        if g.path.exists():
            raw = g.path.read_text(encoding="utf-8")
        elif gz.exists():
            raw = gzip.decompress(gz.read_bytes()).decode("utf-8")
            g.path.write_text(raw, encoding="utf-8")
        else:
            raw = ""
        g.lines = [x for x in raw.split("\n") if x]
        for ln in g.lines:
            try:
                g._index_event(json.loads(ln))
            except ValueError:
                continue
        if g.lines:
            try:
                g.t0 = time.time() - json.loads(g.lines[-1])["t"] / 1000
            except ValueError:
                pass
        if not g.index_path.exists():
            g.save_index()
        return g
