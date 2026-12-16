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
from .talk import ChatError, stream_chat, strip_think
from .util import ApiError, new_id, now, short

log = logging.getLogger("sabha.web_research")

NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}}

# Search profiles. Extended keeps going wave after wave while each wave still finds something new, inside
# hard budgets, and says why it stopped (docs/CLAUAST_PLAN.md section 5).
EXTENDED = {"waves": 6, "max_waves": 8, "queries_per_wave": 3, "pages_per_wave": 5, "time_s": 600, "max_time_s": 900,
            "max_queries": 18, "max_pages": 30, "stale_waves": 2, "sources": 14}
STOP_REASONS = ("single_pass", "max_waves", "sufficient", "no_followups", "saturated", "budget_time",
                "budget_queries", "budget_pages", "cancelled")


def _norm_q(q: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", q.lower()).split())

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


_CONF_RANK = {"serper_shopping": 0, "json_ld": 1, "meta_og": 2, "page_text": 3}


def merge_offers(offers: list[dict]) -> list[dict]:
    """Deduplicate verified offers per (merchant, rounded price, currency), preferring JSON-LD/Shopping over regex."""
    best: dict[tuple[str, str, int], dict] = {}
    for o in offers:
        p = o.get("price")
        if p is None or p <= 0:
            continue
        merch = (o.get("merchant") or webtools.domain_of(o.get("url") or "") or "unknown").lower().strip()
        cur = (o.get("currency") or "").upper()
        key = (merch, cur, int(round(p)))
        rank = _CONF_RANK.get(o.get("verified_via") or "page_text", 4)
        cur_best = best.get(key)
        if cur_best is None or rank < _CONF_RANK.get(cur_best.get("verified_via") or "page_text", 4):
            best[key] = o
    out = sorted(
        best.values(),
        key=lambda x: (
            0 if x.get("in_stock") is not False else 1,
            _CONF_RANK.get(x.get("verified_via") or "page_text", 4) if x.get("price") is None else 0,
            float(x.get("price") or 1e18),
        ),
    )
    return out[:20]


class WebResearchManager:
    def __init__(self, hub):
        self.hub = hub
        self.home = Path(hub.cfg.data_dir) / "web_research"
        self.home.mkdir(parents=True, exist_ok=True)
        self.runs: dict[str, dict] = {}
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

    def _save(self, rec: dict) -> None:
        p = self.home / f"{rec['id']}.json"
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)

    def _summary(self, r: dict) -> dict:
        return {
            "id": r["id"],
            "query": r.get("query") or "",
            "mode": r.get("mode") or "general",
            "depth": r.get("depth") or "deep",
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

    # ------------------------------------------------------------ Main SOTA iterative loop

    async def run(
        self,
        query: str,
        *,
        mode: str = "",
        depth: str = "deep",
        max_rounds: int | None = None,
        owner_context: str = "",
        seed_queries: list[str] | None = None,
        save: bool = True,
        step_cb=None,
        progress_cb=None,
        cancel=None,
        time_budget_s: float | None = None,
    ) -> dict:
        """depth quick: one wave. deep: up to 3 (default 2). extended: up to 8 (default 6) inside the
        EXTENDED budgets, stopping early once the critic is satisfied or two waves in a row find nothing
        new. `cancel()` -> True stops at the next wave boundary and seals what was found."""
        t0 = time.time()
        q = " ".join((query or "").split())[:500]
        if not q:
            raise ApiError(400, "query must be non-empty")
        dl = str(depth).lower()
        depth = dl if dl in ("quick", "extended") else "deep"
        if depth == "quick":
            max_rounds = 1
        elif depth == "extended":
            max_rounds = max(1, min(EXTENDED["max_waves"], int(max_rounds or 0) or EXTENDED["waves"]))
        else:
            max_rounds = max(1, min(3, int(max_rounds or 2)))
        ext = depth == "extended"
        budget_s = min(float(time_budget_s or EXTENDED["time_s"]), EXTENDED["max_time_s"]) if ext else None
        cancelled = (lambda: bool(cancel())) if callable(cancel) else (lambda: False)
        mode_in = str(mode or "").strip().lower()
        inferred_mode = mode_in if mode_in in ("shopping", "tech", "news", "general") else detect_mode(q)
        region = detect_region(q)

        def step(msg: str, **detail) -> None:
            # step_cb gets the plain line (watches, logs); progress_cb also gets the structure the
            # live walk-through draws: the angles searched, the sites read, the gap being chased.
            for cb, args in ((step_cb, (msg,)), (progress_cb, (msg, detail))):
                if cb:
                    try:
                        cb(*args)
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
                 "date": "Dec 2026", "engines": ["demo"], "snippet": f"Live verified source for {q}.", "via": "demo"},
                {"n": 2, "title": f"Verified Listing 2 — {q}", "url": "https://flipkart.com/p/DEMO2", "domain": "flipkart.com",
                 "date": "Dec 2026", "engines": ["demo"], "snippet": f"Secondary comparison source for {q}.", "via": "demo"},
            ]
            report = self._deterministic_report(q, inferred_mode, offers, sources)
            rec = {
                "id": new_id("wr"), "query": q, "mode": inferred_mode, "depth": depth, "region": region,
                "created_ts": now(), "queries_run": [q], "gaps_checked": [], "offers": offers,
                "sources": sources, "report": report,
                "stats": {"rounds": 1, "queries_run": 1, "urls_scanned": 2, "pages_read": 2,
                          "offers_found": len(offers), "engines": ["demo"], "elapsed_s": round(time.time() - t0, 2)},
            }
            if save:
                self._save(rec)
                self.runs[rec["id"]] = rec
            return rec

        # Round 0: Decompose into orthogonal queries
        step(f"Planning multi-angle web search ({inferred_mode})…")
        if seed_queries:
            queries = [str(x).strip()[:150] for x in seed_queries if str(x or "").strip()][:5]
        else:
            plan = await self._llm_json(
                PLAN_SYSTEM,
                f"USER GOAL: {q}\nHINT MODE: {inferred_mode}\nHINT REGION: {region or 'global'}\n"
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

        all_queries: list[str] = []
        all_results: dict[str, dict] = {}
        fetched_pages: dict[str, dict] = {}
        all_offers: list[dict] = []
        engines_used: set[str] = set()
        gaps_checked: list[str] = []
        waves: list[dict] = []
        stop_reason = "single_pass" if max_rounds == 1 else "max_waves"
        stale = 0
        seen_q = {_norm_q(x) for x in queries}

        # Iterative search -> parallel live fetch -> critic gap-fill
        cur_queries = queries
        rounds_done = 0
        for rd in range(1, max_rounds + 1):
            if cancelled():
                stop_reason = "cancelled"
                break
            if ext:
                if rd > 1 and time.time() - t0 > budget_s:  # the first wave always runs
                    stop_reason = "budget_time"
                    break
                room = EXTENDED["max_queries"] - len(all_queries)
                if room <= 0:
                    stop_reason = "budget_queries"
                    break
                cur_queries = cur_queries[:room]
            rounds_done = rd
            before_urls = len(all_results)
            before_pages = sum(1 for p in fetched_pages.values() if p.get("ok"))
            before_domains = {r["domain"] for r in all_results.values()}
            all_queries.extend(cur_queries)
            step(f"Round {rd}/{max_rounds}: searching {len(cur_queries)} angles in parallel…",
                 phase="search", round=rd, queries=list(cur_queries))
            sr = await asyncio.to_thread(
                webtools.multi_search, cur_queries, mode=inferred_mode,
                max_results=14 if rd == 1 else 8, per_engine=6, max_per_domain=2, gl=region,
            )
            engines_used.update(sr.get("engines") or [])
            all_offers.extend(sr.get("offers") or [])
            new_urls: list[str] = []
            for r in sr.get("results") or []:
                nu = webtools.normalize_url(r["url"])
                if nu not in all_results:
                    all_results[nu] = r
                    if nu not in fetched_pages:
                        new_urls.append(r["url"])

            # Parallel live page reading (bypassing 6h cache, extracting JSON-LD prices + Jina JS fallback)
            fetch_n = (6 if depth == "deep" else 4) if rd == 1 else 4
            if ext:
                fetch_n = min(EXTENDED["pages_per_wave"] + (1 if rd == 1 else 0), EXTENDED["max_pages"] - len(fetched_pages))
            if new_urls and fetch_n > 0:
                step(f"Round {rd}/{max_rounds}: reading {min(fetch_n, len(new_urls))} live pages & extracting prices/facts…",
                     phase="read", round=rd, domains=[webtools.domain_of(u) for u in new_urls[:fetch_n]],
                     found=len(all_results))
                pages = await asyncio.to_thread(
                    webtools.fetch_pages_parallel, new_urls, fresh=True, max_pages=fetch_n, max_chars=5200,
                )
                for pg in pages:
                    nu = webtools.normalize_url(pg["url"])
                    fetched_pages[nu] = pg
                    all_offers.extend(pg.get("offers") or [])

            read_now = sum(1 for p in fetched_pages.values() if p.get("ok"))
            new_domains = {r["domain"] for r in all_results.values()} - before_domains
            wave = {"wave": rd, "queries": list(cur_queries), "new_urls": len(all_results) - before_urls,
                    "new_pages": read_now - before_pages, "new_domains": sorted(new_domains)[:8],
                    "elapsed_s": round(time.time() - t0, 1)}
            waves.append(wave)
            if rd >= max_rounds:
                break
            if ext:
                # nothing new read and no new site: a stale wave; two in a row means the web is saturated
                stale = stale + 1 if (wave["new_pages"] == 0 and not new_domains) else 0
                if stale >= EXTENDED["stale_waves"]:
                    stop_reason = "saturated"
                    break
                if len(fetched_pages) >= EXTENDED["max_pages"]:
                    stop_reason = "budget_pages"
                    break
            if cancelled():
                stop_reason = "cancelled"
                break

            # Critic pass: check gaps before deciding whether to run Round 2
            merged_now = merge_offers(all_offers)
            ev_summary = "\n".join(
                f"- {r['title']} ({r['domain']}, {r.get('date') or 'undated'}): {short(r.get('snippet') or '', 160)}"
                for r in list(all_results.values())[:10]
            )
            of_summary = "\n".join(
                f"- {o['merchant']}: {o['price_raw']} ({'in stock' if o.get('in_stock') is not False else 'out of stock'}) — {o.get('title','')[:60]}"
                for o in merged_now[:8]
            )
            crit = await self._llm_json(
                CRITIC_SYSTEM,
                f"GOAL: {q}\nMODE: {inferred_mode}\nQUERIES ALREADY RUN: {all_queries}\n\n"
                f"VERIFIED OFFERS FOUND ({len(merged_now)}):\n{of_summary or '(none yet)'}\n\n"
                f"TOP SOURCES ({len(all_results)}):\n{ev_summary or '(none)'}",
                seat="reader",
                max_tokens=300,
            )
            if not isinstance(crit, dict) or crit.get("sufficient"):
                stop_reason = "sufficient" if isinstance(crit, dict) else "no_followups"
                break
            gap = str(crit.get("gap_reason") or "").strip()
            if gap:
                gaps_checked.append(gap[:200])
            fqs = []
            for x in crit.get("follow_up_queries") or []:
                fq = str(x or "").strip()[:150]
                if fq and _norm_q(fq) not in seen_q:  # never search the same thing twice
                    seen_q.add(_norm_q(fq))
                    fqs.append(fq)
            fqs = fqs[:EXTENDED["queries_per_wave"] if ext else 3]
            if not fqs:
                stop_reason = "no_followups"
                break
            wave["gap"] = gap[:200]
            step(f"Not enough yet: {short(gap, 90) or 'chasing what is missing'}", phase="gap", round=rd, gap=gap[:200],
                 queries=fqs)
            cur_queries = fqs

        merged_offers = merge_offers(all_offers)
        n_sources = EXTENDED["sources"] if ext else 12
        # Build numbered source list (prioritizing pages we actually read & verified)
        ranked_sources = sorted(
            all_results.values(),
            key=lambda r: (
                0 if (webtools.normalize_url(r["url"]) in fetched_pages and fetched_pages[webtools.normalize_url(r["url"])].get("ok")) else 1,
                -(r.get("score") or 0),
            ),
        )[:n_sources]
        sources = []
        evidence_blocks = []
        for idx, r in enumerate(ranked_sources, 1):
            nu = webtools.normalize_url(r["url"])
            pg = fetched_pages.get(nu) or {}
            title = pg.get("title") or r.get("title") or r["domain"]
            date_s = pg.get("date") or r.get("date") or ""
            sources.append({
                "n": idx, "title": title[:160], "url": r["url"], "domain": r["domain"],
                "date": date_s, "engines": r.get("engines") or [],
                "snippet": short(r.get("snippet") or "", 240), "via": pg.get("via") or "snippet",
            })
            excerpt = short(pg.get("text") or r.get("snippet") or "", 1300)
            evidence_blocks.append(
                f"[{idx}] {title} ({r['domain']}{', ' + date_s if date_s else ''})\n"
                f"URL: {r['url']}\n"
                f"EXCERPT:\n{excerpt}"
            )

        offers_block = "\n".join(
            f"- {o['merchant']} | {o.get('title','')[:80]} | {o.get('price_raw') or o.get('price')} | "
            f"{'In stock' if o.get('in_stock') is not False else 'Out of stock'} | "
            f"via={o.get('verified_via')} | {o.get('url','')}"
            for o in merged_offers[:12]
        )

        step(f"Synthesizing verified report from {len(sources)} sources & {len(merged_offers)} offers…",
             phase="write", sources=len(sources), pages=sum(1 for p in fetched_pages.values() if p.get("ok")),
             domains=list(dict.fromkeys(s["domain"] for s in sources))[:8])
        sys_p = SYNTH_SHOPPING if inferred_mode == "shopping" else SYNTH_GENERAL
        usr_p = (
            f"USER GOAL: {q}\n"
            + (f"OWNER CONTEXT: {owner_context[:500]}\n" if owner_context else "")
            + f"VERIFIED STRUCTURED OFFERS ({len(merged_offers)}):\n{offers_block or '(none extracted)'}\n\n"
            + f"FETCHED SOURCES ({len(sources)}):\n\n" + "\n\n---\n\n".join(evidence_blocks[:10])
        )
        if stop_reason == "cancelled":  # sealed as found: no more model time once the owner said stop
            report = self._deterministic_report(q, inferred_mode, merged_offers, sources)
        else:
            report = await self._llm_text(sys_p, usr_p.replace("\n\n---\n\n".join(evidence_blocks[:10]),
                                                               "\n\n---\n\n".join(evidence_blocks[:14 if ext else 10])),
                                          seat="deep", max_tokens=2200 if ext else 1600, timeout_s=240 if ext else 210)
            if not report:
                report = self._deterministic_report(q, inferred_mode, merged_offers, sources)

        rec = {
            "id": new_id("wr"),
            "query": q,
            "mode": inferred_mode,
            "depth": depth,
            "region": region,
            "created_ts": now(),
            "queries_run": all_queries,
            "gaps_checked": gaps_checked,
            "offers": merged_offers,
            "sources": sources,
            "report": report,
            "status": "cancelled" if stop_reason == "cancelled" else "complete",
            "stop_reason": stop_reason,
            "waves": waves,
            "stats": {
                "rounds": rounds_done,
                "queries_run": len(all_queries),
                "urls_scanned": len(all_results),
                "pages_read": sum(1 for p in fetched_pages.values() if p.get("ok")),
                "offers_found": len(merged_offers),
                "engines": sorted(engines_used),
                "elapsed_s": round(time.time() - t0, 2),
            },
        }
        if save:
            self._save(rec)
            self.runs[rec["id"]] = rec
            self._cloud_mirror(rec)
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
            lines.append("No live sources responded for this query. Adding a free `SERPER_API_KEY` or `TAVILY_API_KEY` in Profile unlocks Google Web + Google Shopping.")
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
        out = await mgr(request).run(
            str(b.get("query") or ""),
            mode=str(b.get("mode") or ""),
            depth=str(b.get("depth") or "deep"),
            max_rounds=int(b.get("max_rounds") or 0) or None,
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

    router.add_get("/api/web-research", list_)
    router.add_post("/api/web-research/sync", sync_)
    router.add_post("/api/web-research", create)
    router.add_get("/api/web-research/{id}", get_)
    router.add_get("/api/web-research/{id}/export.md", export_md)
    router.add_delete("/api/web-research/{id}", delete)
