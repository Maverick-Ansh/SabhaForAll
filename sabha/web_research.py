"""SOTA Iterative Deep Web Research & Verified Price Scout (Grok DeepSearch / Perplexity pattern).

Pipeline:
  0) Mode detection (shopping | tech | news | general) + LLM query decomposition into 4-5 orthogonal queries
  1) Parallel multi-engine fan-out + Reciprocal Rank Fusion (webtools.multi_search)
  2) Parallel live page fetching (bypassing stale cache) + schema.org JSON-LD Offer/Price extraction + Jina JS fallback
  3) Critic & gap-fill pass (checks missing merchants, variant mismatches, stale/contradictory claims -> Round 2)
  4) Strictly grounded synthesis with verified comparison tables, exact prices, stock, dates, and real citations [1..N]

Used by:
  - REST API: POST /api/web-research, GET /api/web-research, GET /api/web-research/{id}
  - Ira web errands (_exec_errand)
  - Ira autonomous adaptive-polling Watches (_exec_watch)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import time
from pathlib import Path

from aiohttp import web

from . import webtools
from .codex import _parse_json_obj, _pick_model
from .agent_search import AgentSearch, GitHubAtlas, write_github_atlas_walkthrough
from .persistent_state import PersistentLedger, norm_query
from .search_agent import AutonomousSearchAgent, RetailPriceIntelligence, SearchAuditLogger
from .search_engine import ENGINE_VERSION, NEURAL_HEAD_SYSTEM, SabhaSearchEngine, default_engine, extract_best_passages
from .talk import ChatError, stream_chat, strip_think
from .util import ApiError, new_id, now, short

log = logging.getLogger("sabha.web_research")

NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}}

SHOPPING_RX = re.compile(
    r"\b(price|prices|cheapest|best\s+deal|deals?|buy|discount|coupon|offer|offers|cost|budget|"
    r"under\s*(?:₹|\$|rs\.?|inr|usd)?\s*\d|amazon|flipkart|croma|bestbuy|walmart|macbook|iphone|"
    r"laptop|headphones?|monitor|gpu|rtx|flight|hotel|apartment|rent|compare\s+prices?|in\s+stock)\b",
    re.I,
)
TECH_RX = re.compile(
    r"\b(benchmark|sota|open[- ]source|github|model|llm|vlm|arxiv|paper|framework|library|sdk|"
    r"release|weights|inference|cuda|triton|vllm|world\s+model|agent|architecture)\b",
    re.I,
)
NEWS_RX = re.compile(r"\b(latest|breaking|today|this\s+week|announcement|news|launched|just\s+released)\b", re.I)

PLAN_SYSTEM = (
    "You are Sabha's Web Research Planner. Given a user query and mode, write 4 to 5 sharp, orthogonal web "
    "search queries that together cover merchants/prices, official sources, recent 2025/2026 updates, and "
    "real user reviews/benchmarks. Keep each query concise (3-8 keywords, no fluff). "
    "Reply ONLY with JSON: {\"mode\": \"shopping|tech|news|general\", \"queries\": [\"...\"], \"region\": \"in|us|global\"}."
)

CRITIC_SYSTEM = (
    "You are Sabha's Web Evidence Critic. Inspect the gathered sources and verified prices/facts for the user's goal. "
    "Identify concrete gaps: missing major stores/variants, unverified prices, outdated info, or conflicting claims. "
    "If coverage is already strong, set sufficient=true. Otherwise propose 2-3 surgical follow-up search queries. "
    "Reply ONLY with JSON: {\"sufficient\": true|false, \"gap_reason\": \"...\", \"follow_up_queries\": [\"...\"]}."
)

SYNTH_SHOPPING = (
    "You are Sabha's Live Price & Product Research Analyst. Synthesize ONLY the verified live search results, "
    "structured JSON-LD/Shopping offers, and fetched page excerpts below.\n"
    "Rules:\n"
    "1. NEVER fabricate prices, URLs, stock status, or discounts not explicitly in the evidence.\n"
    "2. Lead with a crisp **Best Pick / Lowest Verified Price** verdict (including exact currency & merchant).\n"
    "3. Include a clean Markdown comparison table: `Merchant | Product / Variant | Verified Price | Stock / Notes | Link`.\n"
    "4. Note any variant caveats (storage/color/region/refurbished), bank offers if seen, and cite sources as [1], [2].\n"
    "5. End with 2-3 sharp buyer takeaways."
)

SYNTH_GENERAL = (
    "You are Sabha's Deep Web Research Analyst (Grok DeepSearch / Perplexity Deep Research style). "
    "Synthesize ONLY the verified sources and fetched page excerpts below.\n"
    "Rules:\n"
    "1. NEVER invent facts, benchmarks, dates, or URLs not present in the evidence.\n"
    "2. Start with a crisp **Executive Answer** (3-5 sentences).\n"
    "3. Organize key verified findings with inline citations [1], [2], and include a structured Markdown comparison "
    "table whenever comparing options, models, or approaches.\n"
    "4. Explicitly flag dates/freshness, conflicting evidence, or gaps if any.\n"
    "5. Keep it dense, concrete, and high-signal."
)


def detect_mode(query: str) -> str:
    q = query or ""
    if SHOPPING_RX.search(q):
        return "shopping"
    if TECH_RX.search(q):
        return "tech"
    if NEWS_RX.search(q):
        return "news"
    return "general"


def detect_region(query: str) -> str:
    q = (query or "").lower()
    if any(k in q for k in ("₹", "inr", "rs.", "rs ", "india", "flipkart", "croma", "amazon.in", "reliance digital", "bengaluru", "mumbai", "delhi", "chennai", "hyderabad")):
        return "in"
    if any(k in q for k in ("usd", "bestbuy", "walmart", "target", "usa", "us ")):
        return "us"
    return ""


def _fallback_queries(query: str, mode: str, region: str) -> list[str]:
    base = " ".join(webtools.keywords(query, 8)) or query.strip()[:80]
    if mode == "shopping":
        if region == "in":
            return [
                f"{base} price India",
                f"{base} amazon.in OR flipkart",
                f"{base} croma OR reliance digital deal",
                f"{base} review reddit",
            ]
        return [
            f"{base} best price buy",
            f"{base} lowest price deal discount",
            f"{base} in stock comparison",
            f"{base} review reddit",
        ]
    if mode == "tech":
        return [
            f"{base} benchmark 2025 2026",
            f"{base} github open source",
            f"{base} comparison analysis",
        ]
    return [query.strip()[:100], f"{base} 2025 2026", f"{base} comparison review"]


_CONF_RANK = {"serper_shopping": 0, "amazon_in_catalog": 1, "flipkart_catalog": 1, "json_ld": 1, "hydration_json": 2, "snapdeal_catalog": 2, "microdata": 3, "meta_og": 4, "page_text": 5, "search_snippet": 6}


def merge_offers(offers: list[dict], *, query: str = "", region: str = "") -> list[dict]:
    """Deduplicate verified offers per (merchant, rounded price, currency) with accessory & outlier protection."""
    if query:
        filtered = RetailPriceIntelligence.filter_and_rank(query, offers, region=region)
        if filtered["offers"]:
            return filtered["offers"]
    best: dict[tuple[str, str, int], dict] = {}
    for o in offers:
        p = o.get("price")
        if p is None or p <= 0:
            continue
        merch = (o.get("merchant") or webtools.domain_of(o.get("url") or "") or "unknown").lower().strip()
        cur = (o.get("currency") or "").upper()
        key = (merch, cur, int(round(p)))
        rank = _CONF_RANK.get(o.get("verified_via") or "page_text", 5)
        cur_best = best.get(key)
        if cur_best is None or rank < _CONF_RANK.get(cur_best.get("verified_via") or "page_text", 5):
            best[key] = o
    out = sorted(
        best.values(),
        key=lambda x: (
            0 if x.get("in_stock") is not False else 1,
            _CONF_RANK.get(x.get("verified_via") or "page_text", 5) if x.get("price") is None else 0,
            float(x.get("price") or 1e18),
        ),
    )
    return out[:20]


class WebResearchManager:
    def __init__(self, hub):
        self.hub = hub
        self.home = Path(hub.cfg.data_dir) / "web_research"
        self.home.mkdir(parents=True, exist_ok=True)
        self._engine: SabhaSearchEngine | None = None
        self.audit_log = SearchAuditLogger(Path(hub.cfg.data_dir) / "search_agent.log")
        self._atlas: GitHubAtlas | None = None
        self.runs: dict[str, dict] = {}
        self._stop_all_persistent: bool = False
        self._stop_ids: set[str] = set()
        self._persistent_tasks: dict[str, asyncio.Task] = {}
        self._remote: dict[str, dict] = {}
        self._remote_ts: float = 0.0
        self._remote_err: str = ""
        for f in sorted(self.home.glob("wr_*.json")):
            try:
                d = json.loads(f.read_text("utf-8"))
                if isinstance(d, dict) and d.get("id"):
                    self.runs[d["id"]] = d
            except (OSError, ValueError):
                continue

    @property
    def engine(self) -> SabhaSearchEngine:
        if self._engine is None:
            self._engine = default_engine(data_dir=self.hub.cfg.data_dir)
        return self._engine

    @engine.setter
    def engine(self, val: SabhaSearchEngine) -> None:
        self._engine = val

    @property
    def atlas(self) -> GitHubAtlas:
        if self._atlas is None:
            self._atlas = GitHubAtlas(Path(self.hub.cfg.data_dir) / "github_atlas.sqlite")
        return self._atlas

    def _save(self, rec: dict) -> None:
        from .util import atomic_write_json
        atomic_write_json(self.home / f"{rec['id']}.json", rec, indent=1)

    def _summary(self, r: dict) -> dict:
        return {
            "id": r["id"],
            "query": r.get("query") or "",
            "mode": r.get("mode") or "general",
            "depth": r.get("depth") or "deep",
            "status": r.get("status") or "done",
            "created_ts": r.get("created_ts") or 0,
            "stats": r.get("stats") or {},
            "top_offer": (r.get("offers") or [None])[0],
            "summary": short((r.get("report") or "").replace("\n", " "), 180),
            "on_box": r["id"] in self.runs,
            "in_cloud": r["id"] in self._remote,
        }

    # ------------------------------------------------------------ HF Cloud archive (sabha-drive/web_research/)

    def _sync(self):
        return getattr(getattr(self.hub, "drive", None), "sync", None)

    def _sync_token(self) -> str:
        s = self._sync()
        return s.token() if s else ""

    def _cloud_status(self) -> dict:
        s = self._sync()
        st = s.status() if s else {"linked": False, "repo": "", "has_token": False}
        return {
            "linked": bool(st.get("linked")),
            "repo": st.get("repo") or "",
            "has_token": bool(st.get("has_token")),
            "count": len(self._remote),
            "error": self._remote_err or st.get("error") or "",
        }

    def _cloud_mirror(self, rec: dict) -> bool:
        if getattr(self.hub.cfg, "demo", False):
            return False
        sync = self._sync()
        if not sync or not sync.token():
            return False
        rid = rec["id"]
        meta = {**self._summary(rec), "in_cloud": True, "on_box": False}
        self._remote[rid] = meta
        rows = sorted(self._remote.values(), key=lambda x: -(x.get("created_ts") or 0))
        items = {
            f"web_research/{rid}.json": self.home / f"{rid}.json",
            "web_research/index.json": json.dumps(rows, indent=1, ensure_ascii=False).encode("utf-8"),
        }
        sync.mirror_later(items, f"sabha web_research: {short(rec.get('query') or rid, 60)}")
        return True

    def _cloud_delete(self, rid: str) -> None:
        if getattr(self.hub.cfg, "demo", False):
            return
        sync = self._sync()
        if not sync or not sync.token():
            return
        rows = sorted(self._remote.values(), key=lambda x: -(x.get("created_ts") or 0))
        extra = {"web_research/index.json": json.dumps(rows, indent=1, ensure_ascii=False).encode("utf-8")}
        if hasattr(sync, "delete_paths_later"):
            sync.delete_paths_later([f"web_research/{rid}.json"], extra_adds=extra, message=f"sabha web_research: remove {rid}")
        else:
            sync.mirror_later(extra, f"sabha web_research: remove {rid}")

    def refresh_cloud(self, force: bool = False) -> dict:
        if getattr(self.hub.cfg, "demo", False):
            return self._cloud_status()
        sync = self._sync()
        if not sync or not sync.token():
            return self._cloud_status()
        if not force and time.time() - self._remote_ts < 90 and self._remote:
            return self._cloud_status()
        try:
            from .drive import _hf_symbols

            _, _, hf_hub_download = _hf_symbols()
            if not sync.state.get("linked"):
                sync.link()
            repo = sync.state.get("repo")
            if not repo:
                return self._cloud_status()
            tok = sync.token()
            cache_dir = self.home / "_cloud_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            rows = []
            try:
                p = hf_hub_download(repo, "web_research/index.json", repo_type="dataset", token=tok,
                                    local_dir=str(cache_dir), force_download=force)
                data = json.loads(Path(p).read_text("utf-8"))
                if isinstance(data, list):
                    rows = data
            except Exception:
                rows = []
            next_map: dict[str, dict] = {}
            for r in rows:
                if isinstance(r, dict) and r.get("id"):
                    next_map[r["id"]] = {**r, "in_cloud": True}
            self._remote = next_map
            self._remote_ts = time.time()
            self._remote_err = ""
        except Exception as e:
            self._remote_err = str(e)[:220]
            log.warning("web_research cloud refresh: %s", e)
        return self._cloud_status()

    def pull_from_cloud(self, rid: str) -> dict:
        if rid in self.runs:
            return self.runs[rid]
        sync = self._sync()
        if not sync or not sync.token():
            raise ApiError(404, "web research run not found")
        from .drive import _hf_symbols

        _, _, hf_hub_download = _hf_symbols()
        if not sync.state.get("linked"):
            sync.link()
        repo = sync.state.get("repo")
        tok = sync.token()
        cache_dir = self.home / "_cloud_cache"
        try:
            p = hf_hub_download(repo, f"web_research/{rid}.json", repo_type="dataset", token=tok, local_dir=str(cache_dir))
            shutil.copy2(p, self.home / f"{rid}.json")
        except Exception as e:
            raise ApiError(404, f"could not pull {rid} from cloud: {str(e)[:160]}") from None
        rec = json.loads((self.home / f"{rid}.json").read_text("utf-8"))
        self.runs[rid] = rec
        return rec

    def list(self) -> list[dict]:
        merged: dict[str, dict] = {}
        for rid, r in self._remote.items():
            merged[rid] = {**r, "in_cloud": True, "on_box": False}
        for rid, r in self.runs.items():
            merged[rid] = {**merged.get(rid, {}), **self._summary(r), "on_box": True, "in_cloud": rid in self._remote}
        return sorted(merged.values(), key=lambda r: -(r.get("created_ts") or 0))[:60]

    def get(self, rid: str) -> dict:
        r = self.runs.get(rid)
        if not r:
            raise ApiError(404, "web research run not found")
        return {**r, "on_box": True, "in_cloud": rid in self._remote}

    def get_or_pull(self, rid: str) -> dict:
        if rid in self.runs:
            return self.get(rid)
        if rid in self._remote or self._sync_token():
            return self.pull_from_cloud(rid)
        raise ApiError(404, "web research run not found")

    def delete(self, rid: str) -> None:
        in_local = rid in self.runs
        in_remote = rid in self._remote
        if not in_local and not in_remote:
            raise ApiError(404, "web research run not found")
        self.runs.pop(rid, None)
        self._remote.pop(rid, None)
        (self.home / f"{rid}.json").unlink(missing_ok=True)
        if in_remote:
            self._cloud_delete(rid)

    # ------------------------------------------------------------ LLM helpers

    def _pick(self, seat: str = "reader") -> dict | None:
        m = _pick_model(self.hub, seat)
        if m and m.get("status") != "starting":
            router = getattr(self.hub, "router", None)
            routed = router.should_route_model(m) if router else None
            return routed or m
        return None

    async def _llm_text(self, system: str, user: str, *, seat: str = "deep", max_tokens: int = 1600, timeout_s: int = 180) -> str:
        if getattr(self.hub.cfg, "demo", False):
            return ""
        model = self._pick(seat) or self._pick("reader") or self._pick("deep")
        if not model or model.get("kind") == "mock":
            return ""
        req_model = {**model, "extra_body": {**(model.get("extra_body") or {}), **NO_THINK}}
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:
            text, _, _ = await stream_chat(self.hub.http, req_model, msgs, max_tokens=max_tokens, timeout_s=timeout_s)
            return strip_think(text).strip()
        except ChatError as e:
            log.warning("web_research llm error: %s", e)
            return ""

    async def _llm_json(self, system: str, user: str, *, seat: str = "reader", max_tokens: int = 450) -> dict | None:
        txt = await self._llm_text(system, user, seat=seat, max_tokens=max_tokens, timeout_s=90)
        return _parse_json_obj(txt) if txt else None

    def stop_run(self, rid: str = "") -> None:
        if rid:
            self._stop_ids.add(rid)
        else:
            self._stop_all_persistent = True

    def start_persistent(
        self,
        query: str,
        *,
        mode: str = "",
        max_rounds: int = 40,
        owner_context: str = "",
        seed_queries: list[str] | None = None,
    ) -> dict:
        """Start a non-blocking async Persistent Web Scout job that checkpoints incrementally every round."""
        q = " ".join((query or "").split())[:500]
        if not q:
            raise ApiError(400, "query must be non-empty")
        mode_in = str(mode or "").strip().lower()
        inferred_mode = mode_in if mode_in in ("shopping", "tech", "news", "general") else detect_mode(q)
        region = detect_region(q)
        wr_id = new_id("wr")
        self._stop_all_persistent = False
        self._stop_ids.discard(wr_id)
        ledger = PersistentLedger(goal=q, mode=inferred_mode)
        init_rec = {
            "id": wr_id,
            "query": q,
            "mode": inferred_mode,
            "depth": "persistent",
            "status": "running",
            "region": region,
            "created_ts": now(),
            "queries_run": [],
            "gaps_checked": [],
            "offers": [],
            "sources": [],
            "report": ledger.render_dossier_md(status="running"),
            "persistent_state": ledger.snapshot(),
            "stats": {"rounds": 0, "queries_run": 0, "urls_scanned": 0, "pages_read": 0,
                      "pages_rejected": 0, "offers_found": 0, "engines": [], "elapsed_s": 0.0},
        }
        self._save(init_rec)
        self.runs[wr_id] = init_rec

        async def _bg() -> None:
            try:
                await self.run(
                    q, mode=mode_in, depth="persistent", max_rounds=max_rounds,
                    owner_context=owner_context, seed_queries=seed_queries, save=True, run_id=wr_id,
                )
            except asyncio.CancelledError:
                cur = self.runs.get(wr_id)
                if cur:
                    cur["status"] = "stopped"
                    self._save(cur)
            except Exception as e:
                log.exception("persistent web_research %s failed", wr_id)
                cur = self.runs.get(wr_id)
                if cur:
                    cur["status"] = "error"
                    cur["error"] = str(e)[:300]
                    self._save(cur)
            finally:
                self._persistent_tasks.pop(wr_id, None)
                self._stop_ids.discard(wr_id)

        self._persistent_tasks[wr_id] = asyncio.create_task(_bg())
        return {**init_rec, "on_box": True, "in_cloud": False}

    # ------------------------------------------------------------ Main SOTA iterative loop

    async def run(
        self,
        query: str,
        *,
        mode: str = "",
        depth: str = "deep",
        max_rounds: int = 2,
        owner_context: str = "",
        seed_queries: list[str] | None = None,
        save: bool = True,
        step_cb=None,
        run_id: str = "",
    ) -> dict:
        t0 = time.time()
        q = " ".join((query or "").split())[:500]
        if not q:
            raise ApiError(400, "query must be non-empty")
        depth_l = str(depth).lower()
        persistent = depth_l == "persistent"
        depth = "persistent" if persistent else ("quick" if depth_l == "quick" else "deep")
        max_rounds = max(1, min(40, int(max_rounds or 40))) if persistent else (1 if depth == "quick" else max(1, min(3, int(max_rounds or 2))))
        if persistent and not run_id:
            self._stop_all_persistent = False
        mode_in = str(mode or "").strip().lower()
        inferred_mode = mode_in if mode_in in ("shopping", "tech", "news", "general") else detect_mode(q)
        region = detect_region(q)

        def step(msg: str) -> None:
            if step_cb:
                try:
                    step_cb(msg)
                except Exception:
                    pass

        # Demo mode: deterministic mock evidence so unit tests & --demo work offline
        if getattr(self.hub.cfg, "demo", False):
            offers = [
                {"title": f"{q} (Standard)", "merchant": "amazon.in", "price": 21990.0, "currency": "INR",
                 "price_raw": "INR 21,990.00", "in_stock": True, "rating": 4.6, "review_count": 1240,
                 "url": "https://amazon.in/dp/DEMO1", "verified_via": "json_ld"},
                {"title": f"{q} (Bundle)", "merchant": "flipkart.com", "price": 22499.0, "currency": "INR",
                 "price_raw": "INR 22,499.00", "in_stock": True, "rating": 4.5, "review_count": 830,
                 "url": "https://flipkart.com/p/DEMO2", "verified_via": "json_ld"},
            ] if inferred_mode == "shopping" else []
            sources = [
                {"n": 1, "title": f"Verified Listing 1 — {q}", "url": "https://amazon.in/dp/DEMO1", "domain": "amazon.in",
                 "date": "Dec 2026", "engines": ["demo"], "snippet": f"Live verified source for {q}.", "via": "demo",
                 "utility": 0.91, "verdict": "high_value", "judge_reason": "dense_verified_evidence"},
                {"n": 2, "title": f"Verified Listing 2 — {q}", "url": "https://flipkart.com/p/DEMO2", "domain": "flipkart.com",
                 "date": "Dec 2026", "engines": ["demo"], "snippet": f"Secondary comparison source for {q}.", "via": "demo",
                 "utility": 0.86, "verdict": "high_value", "judge_reason": "dense_verified_evidence"},
            ]
            report = self._deterministic_report(q, inferred_mode, offers, sources)
            route_demo = self.engine.head.route(q, mode_in)
            rec = {
                "id": run_id or new_id("wr"), "query": q, "mode": inferred_mode, "depth": depth, "status": "done", "region": region,
                "created_ts": now(), "queries_run": [q], "gaps_checked": [], "offers": offers,
                "sources": sources, "report": report,
                "decision_audit": {
                    "engine": "sabha-inhouse-v1", "intent": route_demo["intent"], "freshness": route_demo["freshness"],
                    "entities": route_demo["entities"], "neural_head_used": False, "candidates_triaged": 3,
                    "pre_dropped": 1, "fetched_total": 2, "kept_high_value": 2, "kept_usable": 0,
                    "rejected_useless": 0, "local_index_hits": 0,
                    "rejected_samples": [{"url": "https://pinterest.com/pin/demo", "domain": "pinterest.com",
                                          "title": "Demo Pin", "stage": "pre_fetch", "utility": 0.14,
                                          "reason": "low_value_or_login_wall_domain"}],
                },
                "stats": {"rounds": 1, "queries_run": 1, "urls_scanned": 3, "pages_read": 2,
                          "offers_found": len(offers), "engines": ["demo"], "elapsed_s": round(time.time() - t0, 2)},
            }
            if save:
                self._save(rec)
                self.runs[rec["id"]] = rec
                self._cloud_mirror(rec)
            return rec

        # Stage 0: Front-Head Intent & Source Routing + Orthogonal Query Decomposition
        wr_id = run_id or new_id("wr")
        ledger = PersistentLedger(goal=q, mode=inferred_mode) if persistent else None
        route = self.engine.head.route(q, mode_in)
        bf_obs = getattr(getattr(self.hub, "battlefield", None), "observer", None)
        bf_rid = ""
        if bf_obs is not None:
            try:
                m_pick = self._pick("deep") or self._pick("reader")
                m_lbl = (m_pick.get("name") if isinstance(m_pick, dict) else "") or "Sabha WebScout"
                bf_rid = bf_obs.start_web_research(wr_id, q, inferred_mode, route, model_name=m_lbl)
            except Exception:
                bf_rid = ""
        step(f"Front-Head routing ({route['intent']} · {route['freshness']}) & planning search angles…")
        if seed_queries:
            queries = [str(x).strip()[:150] for x in seed_queries if str(x or "").strip()][:5]
        else:
            plan = await self._llm_json(
                PLAN_SYSTEM,
                f"USER GOAL: {q}\nHINT MODE: {inferred_mode}\nINTENT: {route['intent']}\nHINT REGION: {region or 'global'}\n"
                + (f"OWNER CONTEXT: {owner_context[:400]}\n" if owner_context else ""),
                seat="reader",
                max_tokens=320,
            )
            if isinstance(plan, dict):
                if not mode_in and str(plan.get("mode") or "").lower() in ("shopping", "tech", "news", "general"):
                    inferred_mode = str(plan["mode"]).lower()
                if not region and str(plan.get("region") or "").lower() in ("in", "us"):
                    region = str(plan["region"]).lower()
                pqs = [str(x).strip()[:150] for x in (plan.get("queries") or []) if str(x or "").strip()]
                queries = pqs[:5] if pqs else _fallback_queries(q, inferred_mode, region)
            else:
                queries = _fallback_queries(q, inferred_mode, region)
            route = self.engine.head.route(q, inferred_mode)

        all_queries: list[str] = []
        visited_q_norm: set[str] = set()
        all_results: dict[str, dict] = {}
        kept_pages: dict[str, dict] = {}
        snippet_pool: dict[str, dict] = {}
        rejected_audit: list[dict] = []
        all_offers: list[dict] = []
        engines_used: set[str] = set()
        gaps_checked: list[str] = []
        total_triaged = 0
        total_pre_dropped = 0
        total_fetched = 0
        local_index_hits = 0
        neural_head_used = False
        consec_zero_gain = 0
        stop_reason = "completed"

        # Iterative In-House Discovery -> Stage-1 Front-Head Triage -> Stage-2 Utility Judge + Adaptive Backfill -> Critic
        cur_queries = queries
        rounds_done = 0
        for rd in range(1, max_rounds + 1):
            if persistent and (self._stop_all_persistent or wr_id in self._stop_ids):
                stop_reason = "user_stopped"
                break
            # Deduplicate queries so we NEVER repeat identical searches across rounds
            dedup_q = []
            for cq in cur_queries:
                nq = norm_query(cq)
                if nq and nq not in visited_q_norm:
                    visited_q_norm.add(nq)
                    dedup_q.append(cq)
            if not dedup_q and ledger is not None:
                for fit in ledger.pop_frontier(3):
                    if fit.kind in ("websearch", "papers"):
                        nq = norm_query(fit.target)
                        if nq and nq not in visited_q_norm:
                            visited_q_norm.add(nq)
                            dedup_q.append(fit.target)
            if not dedup_q:
                stop_reason = "saturated"
                break
            cur_queries = dedup_q
            rounds_done = rd
            before_pages = len(kept_pages)
            before_offers = len(all_offers)
            all_queries.extend(cur_queries)
            step(f"Round {rd}/{max_rounds}: in-house multi-provider discovery ({len(cur_queries)} angles)…")
            disc = await asyncio.to_thread(
                self.engine.discover, cur_queries, mode_hint=inferred_mode,
                max_results=18 if rd == 1 else 10, per_engine=6, max_per_domain=2, gl=region,
            )
            engines_used.update(disc.get("engines") or [])
            all_offers.extend(disc.get("offers") or [])

            fresh_cands: list[dict] = []
            for r in disc.get("results") or []:
                nu = webtools.normalize_url(r["url"])
                if nu not in all_results:
                    all_results[nu] = r
                    if "local_index" in (r.get("engines") or []):
                        local_index_hits += 1
                    if nu not in kept_pages:
                        fresh_cands.append(r)

            if ledger is not None:
                ledger.round_num = rd
                ledger.ingest_search_results("websearch", cur_queries[0], fresh_cands, round_num=rd)

            if fresh_cands:
                # Stage 1: Front-Head Pre-Fetch Triage (deterministic + optional local GPU neural head)
                step(f"Round {rd}/{max_rounds}: Front-Head triaging {len(fresh_cands)} candidates (filtering spam/paywalls/off-topic)…")
                pre = self.engine.head.triage_candidates(q, route, fresh_cands)
                neural_map: dict[int, dict] | None = None
                if depth in ("deep", "persistent") and len(pre["all"]) >= 4 and rd == 1:
                    top_for_head = pre["all"][:14]
                    cand_lines = "\n".join(
                        f"[{i}] ({c['domain']}, pre={c['utility_pred']}) {short(c.get('title') or '', 85)} — {short(c.get('snippet') or '', 130)}"
                        for i, c in enumerate(top_for_head, 1)
                    )
                    head_json = await self._llm_json(
                        NEURAL_HEAD_SYSTEM,
                        f"QUERY: {q}\nINTENT: {route['intent']} | FRESHNESS: {route['freshness']}\n\nCANDIDATES:\n{cand_lines}",
                        seat="reader",
                        max_tokens=480,
                    )
                    if isinstance(head_json, dict) and isinstance(head_json.get("decisions"), list):
                        neural_map = {}
                        for d in head_json["decisions"]:
                            if isinstance(d, dict) and d.get("id") is not None:
                                try:
                                    neural_map[int(d["id"])] = d
                                except (TypeError, ValueError):
                                    pass
                        if neural_map:
                            neural_head_used = True
                            pre = self.engine.head.triage_candidates(q, route, fresh_cands, neural_decisions=neural_map)

                total_triaged += len(pre["all"])
                total_pre_dropped += len(pre["dropped"])
                for d in pre["dropped"]:
                    rejected_audit.append({
                        "url": d["url"], "domain": d["domain"], "title": short(d.get("title") or d["domain"], 90),
                        "stage": "pre_fetch", "utility": d.get("utility_pred", 0.0),
                        "reason": (d.get("pre_reasons") or ["low_predicted_utility"])[0],
                    })
                for s in pre["snippet_only"]:
                    snippet_pool[webtools.normalize_url(s["url"])] = s

                # Stage 2: Parallel In-House Fetch + Post-Fetch Utility Judge + Automatic Backfill!
                target_good = (6 if depth in ("deep", "persistent") else 4) if rd == 1 else 3
                max_fetch = (11 if depth in ("deep", "persistent") else 6) if rd == 1 else 6
                if pre["to_fetch"]:
                    step(f"Round {rd}/{max_rounds}: fetching & judging top {min(len(pre['to_fetch']), max_fetch)} sources (auto-backfill on useless pages)…")
                    fj = await asyncio.to_thread(
                        self.engine.fetch_and_judge_with_backfill,
                        q, route, pre["to_fetch"],
                        target_good=target_good, max_fetch_total=max_fetch, max_chars=10000,
                    )
                    total_fetched += fj["fetched_total"]
                    for pg in fj["kept"]:
                        nu = webtools.normalize_url(pg["url"])
                        kept_pages[nu] = pg
                        all_offers.extend(pg.get("offers") or [])
                        if ledger is not None:
                            ledger.ingest_page_read(pg["url"], pg.get("title") or "", pg.get("text") or pg.get("best_excerpt") or "", round_num=rd)
                    rejected_audit.extend(fj["rejected"])

            # In Persistent Mode, also follow up to 2 high-priority discovered `webread` frontier leads (e.g. GitHub user profiles / repos)
            if persistent and ledger is not None:
                direct_reads = [it for it in ledger.peek_frontier(8) if it.kind == "webread"][:2]
                for it in direct_reads:
                    nu = webtools.normalize_url(it.target)
                    if nu in kept_pages or nu in ledger.visited_urls:
                        continue
                    try:
                        pg = await asyncio.to_thread(webtools.fetch_live_page, it.target, max_chars=8000)
                        if pg.get("ok") and pg.get("text"):
                            total_fetched += 1
                            pg_rec = {
                                **pg,
                                "best_excerpt": pg["text"][:2200],
                                "utility": 0.9,
                                "verdict": "high_value",
                                "judge_reason": "frontier_primary_read",
                                "engines": ["frontier_webread"],
                            }
                            kept_pages[nu] = pg_rec
                            ledger.ingest_page_read(it.target, pg.get("title") or "", pg["text"], round_num=rd)
                    except Exception:
                        ledger.visited_urls.add(nu)

            new_pages_rd = len(kept_pages) - before_pages
            new_offers_rd = len(all_offers) - before_offers
            if new_pages_rd <= 0 and new_offers_rd <= 0:
                consec_zero_gain += 1
            else:
                consec_zero_gain = 0

            if ledger is not None:
                ledger.round_history.append({
                    "round": rd,
                    "queries": list(cur_queries),
                    "new_pages": max(0, new_pages_rd),
                    "new_offers": max(0, new_offers_rd),
                    "total_pages": len(kept_pages),
                    "total_entities": len(ledger.entities),
                    "frontier_remaining": len(ledger.peek_frontier(50)),
                })

            if bf_obs is not None and bf_rid:
                try:
                    bf_obs.log_web_round(
                        wr_id, rd, cur_queries, sorted(engines_used),
                        list(kept_pages.values())[:8] or fresh_cands[:6],
                        {"intent": route["intent"], "freshness": route["freshness"],
                         "candidates_triaged": total_triaged, "pre_dropped": total_pre_dropped,
                         "fetched_total": total_fetched, "rejected_useless": len(rejected_audit)},
                        elapsed_ms=(time.time() - t0) * 1000.0,
                    )
                except Exception:
                    pass

            # Checkpoint incrementally to disk after EVERY round in persistent mode so Stop / Refresh never loses progress!
            if persistent and save:
                live_offers = merge_offers(all_offers, query=q, region=region)
                live_sources = [
                    {
                        "n": idx, "title": (pg.get("title") or pg.get("domain") or "")[:160],
                        "url": pg["url"], "domain": pg.get("domain") or webtools.domain_of(pg["url"]),
                        "date": pg.get("date") or "", "engines": pg.get("engines") or [],
                        "snippet": short(pg.get("snippet") or pg.get("best_excerpt") or "", 240),
                        "via": pg.get("via") or "snippet",
                        "utility": round(float(pg.get("utility") or 0.7), 2),
                        "verdict": pg.get("verdict") or "usable",
                        "judge_reason": pg.get("judge_reason") or "verified",
                    }
                    for idx, pg in enumerate(sorted(kept_pages.values(), key=lambda x: -float(x.get("utility") or 0.0))[:20], 1)
                ]
                interim = {
                    "id": wr_id, "battlefield_id": bf_rid, "query": q, "mode": inferred_mode,
                    "depth": depth, "status": "running", "region": region, "created_ts": now(),
                    "queries_run": list(all_queries), "gaps_checked": list(gaps_checked),
                    "offers": live_offers, "sources": live_sources,
                    "report": ledger.render_dossier_md(status="running") if ledger else self._deterministic_report(q, inferred_mode, live_offers, live_sources),
                    "persistent_state": ledger.snapshot() if ledger else {},
                    "stats": {
                        "rounds": rounds_done, "queries_run": len(all_queries),
                        "urls_scanned": len(all_results), "pages_read": len(kept_pages),
                        "pages_rejected": len(rejected_audit), "offers_found": len(live_offers),
                        "engines": sorted(engines_used), "elapsed_s": round(time.time() - t0, 2),
                    },
                }
                self._save(interim)
                self.runs[wr_id] = interim

            if rd >= max_rounds:
                stop_reason = "max_rounds"
                break
            if persistent and (self._stop_all_persistent or wr_id in self._stop_ids):
                stop_reason = "user_stopped"
                break
            if persistent and consec_zero_gain >= 3 and (ledger is None or not ledger.peek_frontier(1)):
                stop_reason = "saturated"
                break

            # Critic pass: check gaps before deciding whether to run the next round
            merged_now = merge_offers(all_offers, query=q, region=region)
            ev_summary = "\n".join(
                f"- [{pg.get('verdict')}, {int(round((pg.get('utility') or 0)*100))}%] {pg.get('title')} ({pg.get('domain')}, {pg.get('date') or 'undated'}): {short(pg.get('best_excerpt') or pg.get('snippet') or '', 160)}"
                for pg in list(kept_pages.values())[:8]
            )
            of_summary = "\n".join(
                f"- {o['merchant']}: {o['price_raw']} ({'in stock' if o.get('in_stock') is not False else 'out of stock'}) — {o.get('title','')[:60]}"
                for o in merged_now[:8]
            )
            crit = await self._llm_json(
                CRITIC_SYSTEM,
                f"GOAL: {q}\nMODE: {inferred_mode}\nINTENT: {route['intent']}\nROUND: {rd} ({'PERSISTENT — PROPOSE 2-3 GENUINELY NEW UNTRIED ANGLES NOT IN QUERIES ALREADY RUN' if persistent else 'standard'})\nQUERIES ALREADY RUN: {all_queries[-16:]}\n\n"
                f"VERIFIED HIGH-VALUE PAGES ({len(kept_pages)}) | REJECTED USELESS ({len(rejected_audit)}):\n{ev_summary or '(none yet)'}\n\n"
                f"VERIFIED OFFERS FOUND ({len(merged_now)}):\n{of_summary or '(none yet)'}",
                seat="reader",
                max_tokens=300,
            )
            if not persistent and (not isinstance(crit, dict) or (crit.get("sufficient") and len(kept_pages) >= 3)):
                break
            gap = str((crit or {}).get("gap_reason") or "").strip() if isinstance(crit, dict) else ""
            if gap:
                gaps_checked.append(gap[:200])
            raw_fqs = [str(x).strip()[:150] for x in ((crit or {}).get("follow_up_queries") or []) if str(x or "").strip()][:4] if isinstance(crit, dict) else []
            fqs = [fq for fq in raw_fqs if norm_query(fq) not in visited_q_norm][:3]
            if not fqs and persistent and ledger is not None:
                # Pull fresh orthogonal queries from the Persistent Frontier instead of repeating or padding!
                for fit in ledger.pop_frontier(3):
                    if fit.kind in ("websearch", "papers") and norm_query(fit.target) not in visited_q_norm:
                        fqs.append(fit.target)
            if not fqs:
                stop_reason = "saturated" if persistent else "completed"
                break
            cur_queries = fqs

        merged_offers = merge_offers(all_offers, query=q, region=region)

        # Rank verified high-value/usable pages first (by utility score), then top snippet_only if needed
        verified_list = sorted(kept_pages.values(), key=lambda x: -float(x.get("utility") or 0.0))
        extra_snips = [
            s for nu, s in sorted(snippet_pool.items(), key=lambda kv: -float(kv[1].get("utility_pred") or 0.0))
            if nu not in kept_pages
        ]
        combined_sources = verified_list[:10] + extra_snips[:max(0, 10 - len(verified_list))]

        sources = []
        evidence_blocks = []
        for idx, item in enumerate(combined_sources, 1):
            is_verified = "best_excerpt" in item
            title = item.get("title") or item.get("domain") or ""
            date_s = item.get("date") or ""
            util = float(item.get("utility") if is_verified else item.get("utility_pred") or 0.45)
            verdict = item.get("verdict") if is_verified else "snippet_only"
            j_reason = item.get("judge_reason") if is_verified else ((item.get("pre_reasons") or ["snippet_only"])[0])
            sources.append({
                "n": idx, "title": title[:160], "url": item["url"], "domain": item.get("domain") or webtools.domain_of(item["url"]),
                "date": date_s, "engines": item.get("engines") or [],
                "snippet": short(item.get("snippet") or item.get("best_excerpt") or "", 240),
                "via": item.get("via") or "snippet",
                "utility": round(util, 2),
                "verdict": verdict,
                "judge_reason": j_reason,
            })
            excerpt = item.get("best_excerpt") or short(item.get("text") or item.get("snippet") or "", 1500)
            evidence_blocks.append(
                f"[{idx}] {title} ({item.get('domain')}{', ' + date_s if date_s else ''} | utility={int(round(util * 100))}% {verdict})\n"
                f"URL: {item['url']}\n"
                f"TOP PASSAGES:\n{excerpt}"
            )

        offers_block = "\n".join(
            f"- {o['merchant']} | {o.get('title','')[:80]} | {o.get('price_raw') or o.get('price')} | "
            f"{'In stock' if o.get('in_stock') is not False else 'Out of stock'} | "
            f"via={o.get('verified_via')} | {o.get('url','')}"
            for o in merged_offers[:12]
        )

        kept_hv = sum(1 for p in kept_pages.values() if p.get("verdict") == "high_value")
        kept_us = sum(1 for p in kept_pages.values() if p.get("verdict") == "usable")
        post_rej = sum(1 for r in rejected_audit if r.get("stage") == "post_fetch")
        decision_audit = {
            "engine": ENGINE_VERSION,
            "intent": route["intent"],
            "freshness": route["freshness"],
            "entities": route["entities"],
            "neural_head_used": neural_head_used,
            "online_head": self.engine.head.calibrator.stats(),
            "cache_hit_rate": self.engine.query_cache.stats().get("hit_rate", 0.0),
            "candidates_triaged": total_triaged,
            "pre_dropped": total_pre_dropped,
            "fetched_total": total_fetched,
            "kept_high_value": kept_hv,
            "kept_usable": kept_us,
            "rejected_useless": post_rej,
            "local_index_hits": local_index_hits,
            "rejected_samples": rejected_audit[:16],
        }

        step(f"Synthesizing verified report from {len(kept_pages)} high-signal pages ({len(rejected_audit)} useless filtered)…")
        sys_p = SYNTH_SHOPPING if inferred_mode == "shopping" else SYNTH_GENERAL
        usr_p = (
            f"USER GOAL: {q}\n"
            + (f"OWNER CONTEXT: {owner_context[:500]}\n" if owner_context else "")
            + f"VERIFIED STRUCTURED OFFERS ({len(merged_offers)}):\n{offers_block or '(none extracted)'}\n\n"
            + f"VERIFIED HIGH-UTILITY SOURCES ({len(sources)} — {len(rejected_audit)} useless/spam/paywall pages already filtered out):\n\n"
            + "\n\n---\n\n".join(evidence_blocks[:10])
        )
        report = await self._llm_text(sys_p, usr_p, seat="deep", max_tokens=1600, timeout_s=210)
        if not report:
            report = self._deterministic_report(q, inferred_mode, merged_offers, sources)

        if bf_obs is not None and bf_rid:
            try:
                await bf_obs.finish_web_research(wr_id, report)
            except Exception:
                pass

        rec = {
            "id": wr_id,
            "battlefield_id": bf_rid,
            "query": q,
            "mode": inferred_mode,
            "depth": depth,
            "status": "done",
            "stop_reason": stop_reason,
            "region": region,
            "created_ts": now(),
            "queries_run": all_queries,
            "gaps_checked": gaps_checked,
            "offers": merged_offers,
            "sources": sources,
            "report": report,
            "decision_audit": decision_audit,
            "persistent_state": ledger.snapshot() if ledger else {},
            "stats": {
                "rounds": rounds_done,
                "queries_run": len(all_queries),
                "urls_scanned": len(all_results),
                "pages_read": len(kept_pages),
                "pages_rejected": len(rejected_audit),
                "offers_found": len(merged_offers),
                "engines": sorted(engines_used),
                "elapsed_s": round(time.time() - t0, 2),
            },
        }
        if save:
            self._save(rec)
            self.runs[rec["id"]] = rec
            self._cloud_mirror(rec)
        self.audit_log.log_run(
            kind="web_scout_report",
            goal=q,
            intent=route["intent"],
            region=region,
            queries=all_queries,
            engines=sorted(engines_used),
            offers=merged_offers,
            sources=sources,
            rejected=rejected_audit,
            elapsed_ms=(time.time() - t0) * 1000.0,
            report_preview=report,
            gaps=gaps_checked,
        )
        return rec

    @staticmethod
    def _deterministic_report(query: str, mode: str, offers: list[dict], sources: list[dict]) -> str:
        lines = [f"### Live Web Research: {query}", ""]
        if offers:
            best = offers[0]
            lines.append(f"**Lowest Verified Price:** **{best.get('price_raw') or best.get('price')}** at **{best.get('merchant')}** — [View listing]({best.get('url','')})")
            lines.append("")
            lines.append("| Merchant | Product | Verified Price | Stock | Link |")
            lines.append("|---|---|---|---|---|")
            for o in offers[:8]:
                st = "In stock" if o.get("in_stock") is not False else "Out of stock"
                lines.append(f"| {o.get('merchant','')} | {short(o.get('title',''), 48)} | {o.get('price_raw') or o.get('price')} | {st} | [Open]({o.get('url','')}) |")
            lines.append("")
        if sources:
            lines.append("**Verified Sources:**")
            for s in sources[:8]:
                dt = f" ({s['date']})" if s.get("date") else ""
                lines.append(f"- [{s['n']}] **[{s['title']}]({s['url']})**{dt} — {s['snippet']}")
        elif not offers:
            lines.append("No high-utility live sources responded for this query. Try broadening the keywords or re-running Deep Scout.")
        return "\n".join(lines)


def add_routes(router: web.UrlDispatcher, hub_of, body_of) -> None:
    def mgr(req) -> WebResearchManager:
        return hub_of(req).web_research

    async def list_(request):
        m = mgr(request)
        if m._remote_ts == 0 and m._sync_token() and not getattr(m.hub.cfg, "demo", False):
            await asyncio.to_thread(m.refresh_cloud, False)
        return web.json_response({"runs": m.list(), "cloud": m._cloud_status()})

    async def sync_(request):
        m = mgr(request)
        cl = await asyncio.to_thread(m.refresh_cloud, True)
        return web.json_response({"runs": m.list(), "cloud": cl})

    async def create(request):
        b = await body_of(request)
        depth = str(b.get("depth") or "deep").strip().lower()
        m = mgr(request)
        if depth == "persistent" and not b.get("sync") and not getattr(m.hub.cfg, "demo", False):
            out = m.start_persistent(
                str(b.get("query") or ""),
                mode=str(b.get("mode") or ""),
                max_rounds=int(b.get("max_rounds") or 40),
            )
            return web.json_response(out, status=202)
        out = await m.run(
            str(b.get("query") or ""),
            mode=str(b.get("mode") or ""),
            depth=depth,
            max_rounds=int(b.get("max_rounds") or 2),
        )
        return web.json_response(out, status=201)

    async def get_(request):
        return web.json_response(await asyncio.to_thread(mgr(request).get_or_pull, request.match_info["id"]))

    async def export_md(request):
        rec = await asyncio.to_thread(mgr(request).get_or_pull, request.match_info["id"])
        safe = re.sub(r"[^A-Za-z0-9._\-]+", "_", rec.get("query") or rec["id"]).strip("_")[:60] or rec["id"]
        headers = {"Cache-Control": "no-cache"}
        if request.query.get("download") == "1":
            headers["Content-Disposition"] = f'attachment; filename="{safe}-scout.md"'
        return web.Response(text=rec.get("report") or "", content_type="text/markdown", charset="utf-8", headers=headers)

    async def delete(request):
        mgr(request).delete(request.match_info["id"])
        return web.json_response({"ok": True})

    async def engine_status(request):
        return web.json_response(await asyncio.to_thread(mgr(request).engine.status))

    async def triage_dryrun(request):
        b = await body_of(request)
        q = str(b.get("query") or "").strip()
        if not q:
            raise ApiError(400, "query must be non-empty")
        mode_h = str(b.get("mode") or "")
        eng = mgr(request).engine
        disc = await asyncio.to_thread(eng.discover, [q], mode_hint=mode_h, max_results=16, per_engine=6)
        tri = eng.head.triage_candidates(q, disc["route"], disc["results"])
        return web.json_response({
            "query": q,
            "route": disc["route"],
            "engines": disc["engines"],
            "to_fetch": tri["to_fetch"],
            "snippet_only": tri["snippet_only"],
            "dropped": tri["dropped"],
        })

    async def batch_search(request):
        b = await body_of(request)
        qs = [str(x).strip() for x in (b.get("queries") or []) if str(x).strip()]
        if not qs:
            raise ApiError(400, "queries must be a non-empty list")
        if len(qs) > 200:
            raise ApiError(400, "at most 200 queries per batch API call")
        conc = max(1, min(32, int(b.get("max_concurrency") or 12)))
        mode_h = str(b.get("mode") or "")
        eng = mgr(request).engine
        out = await asyncio.to_thread(eng.search_batch, qs, max_concurrency=conc, mode_hint=mode_h)
        return web.json_response({"count": len(out), "results": out, "telemetry": eng.telemetry.snapshot()})

    async def agent_research(request):
        b = await body_of(request)
        goal = str(b.get("query") or b.get("goal") or "").strip()
        if not goal:
            raise ApiError(400, "query must be non-empty")
        mode_h = str(b.get("mode") or "")
        max_hops = max(1, min(2, int(b.get("max_hops") or 2)))
        target_sources = max(2, min(14, int(b.get("target_sources") or 8)))
        agent = AutonomousSearchAgent(mgr(request).engine)
        out = await asyncio.to_thread(agent.research, goal, mode_hint=mode_h, max_hops=max_hops, target_sources=target_sources)
        return web.json_response(out)

    async def agent_log(request):
        tail_n = max(10, min(2000, int(request.query.get("tail") or 250)))
        m = mgr(request)
        txt = await asyncio.to_thread(m.audit_log.tail, tail_n)
        return web.json_response({"log_file": str(m.audit_log.path), "lines": len(txt.splitlines()), "text": txt})

    async def agent_search_ep(request):
        b = await body_of(request)
        q = str(b.get("query") or "").strip()
        if not q:
            raise ApiError(400, "query must be non-empty")
        m = mgr(request)
        runner = AgentSearch(m.hub.cfg.data_dir, atlas_path=m.atlas.path)
        runner.engine = m.engine
        runner.atlas = m.atlas
        out = await asyncio.to_thread(
            runner.search,
            q,
            include_web=bool(b.get("include_web", True)),
            include_github_atlas=bool(b.get("include_github_atlas", True)),
            github_domain=str(b.get("domain") or ""),
            min_stars=int(b.get("min_stars") or 0),
            limit=max(1, min(40, int(b.get("limit") or 12))),
        )
        return web.json_response(out)

    async def github_atlas_stats(request):
        return web.json_response(await asyncio.to_thread(mgr(request).atlas.summary))

    async def github_atlas_search(request):
        q = request.query.get("q", "").strip()
        tier = request.query.get("tier", "").strip()
        dom = request.query.get("domain", "").strip()
        lang = request.query.get("language", "").strip()
        min_s = int(request.query.get("min_stars") or 0)
        lim = max(1, min(100, int(request.query.get("limit") or 25)))
        t0 = time.perf_counter()
        hits = await asyncio.to_thread(mgr(request).atlas.search, q, star_tier=tier, domain=dom, language=lang, min_stars=min_s, limit=lim)
        return web.json_response({"query": q, "count": len(hits), "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2), "repos": hits})

    async def github_atlas_walkthrough(request):
        m = mgr(request)
        wf = Path(m.hub.cfg.data_dir) / "github_atlas_walkthrough.md"
        if not wf.exists() or request.query.get("refresh") == "1":
            await asyncio.to_thread(write_github_atlas_walkthrough, m.atlas, wf)
        return web.Response(text=wf.read_text("utf-8", errors="replace"), content_type="text/markdown", charset="utf-8")

    async def stop_persistent(request):
        mgr(request).stop_run("")
        return web.json_response({"ok": True})

    async def stop_persistent_one(request):
        rid = request.match_info["id"]
        mgr(request).stop_run(rid)
        return web.json_response({"ok": True, "id": rid})

    router.add_get("/api/web-research", list_)
    router.add_post("/api/web-research/stop", stop_persistent)
    router.add_post("/api/web-research/{id}/stop", stop_persistent_one)
    router.add_get("/api/web-research/engine", engine_status)
    router.add_get("/api/web-research/agent/log", agent_log)
    router.add_post("/api/web-research/triage", triage_dryrun)
    router.add_post("/api/web-research/batch", batch_search)
    router.add_post("/api/web-research/agent", agent_research)
    router.add_post("/api/agent-search", agent_search_ep)
    router.add_get("/api/github-atlas/stats", github_atlas_stats)
    router.add_get("/api/github-atlas/search", github_atlas_search)
    router.add_get("/api/github-atlas/walkthrough", github_atlas_walkthrough)
    router.add_post("/api/web-research/sync", sync_)
    router.add_post("/api/web-research", create)
    router.add_get("/api/web-research/{id}", get_)
    router.add_get("/api/web-research/{id}/export.md", export_md)
    router.add_delete("/api/web-research/{id}", delete)
