"""Sabha Autonomous Multi-Hop Search Agent of the Future (v3).

Built directly on top of `sabha-inhouse-v3` (100% zero-key, zero CAPTCHA bypass):
  1) RetailPriceIntelligence:
       - Clean merchant canonicalizer (Amazon India/US, Flipkart, Croma, Reliance Digital,
         Best Buy, Walmart, Official Brand Store, etc.)
       - Accessory & spare-part filter (drops ₹499 earpads/cases/cables/screen-guards when
         searching for ₹24,990 headphones or laptops — unless user asked for an accessory!)
       - Median-cluster outlier price guard (rejects misparsed model-number prices or 10x anomalies)
       - Ranked verified price ladder (serper_shopping > json_ld > hydration_json > microdata >
         page_text > search_snippet) with market spread & savings analytics
  2) EvidenceGraph:
       - Extracts structured quantitative facts (prices, benchmarks, latency, percentages, specs)
         and Markdown tables across all verified sources
       - Detects cross-source consensus (2+ independent domains agreeing) vs contradictions
  3) AutonomousSearchAgent:
       - Multi-entity comparison splitter (`X vs Y`) + orthogonal angle planner (for shopping:
         auto-includes clean merchant-triangulation angles for Amazon/Flipkart/Croma/BestBuy/reviews)
       - Parallel Wave-1 execution across the 16-provider mesh + clean API fast-paths
       - Autonomous Evidence Gap Critic -> surgical Wave-2 follow-up search if gaps remain
       - Deterministic + structured dossier ready for UI, API (`POST /api/web-research/agent`), or LLM synthesis
"""
from __future__ import annotations

import re
import statistics
import time
from typing import Callable

from . import search_engine as se
from . import webtools

# ---------------------------------------------------------------- Retail Price Intelligence

_ACCESSORY_RX = re.compile(
    r"\b(ear\s*pads?|ear\s*cushions?|replacement\s+(?:pad|cable|band|part|tip)|carrying\s+case|"
    r"hard\s+case|silicone\s+cover|protective\s+(?:case|cover|skin|shell)|screen\s+(?:guard|protector)|"
    r"tempered\s+glass|charging\s+cable|aux\s+cable|adapter|dongle|headband\s+cover|stand|holder|"
    r"sticker|decal|pouch|skin\s+wrap|refurbished\s+parts|foam\s+tips?)\b",
    re.I,
)

_MERCHANT_ALIASES = {
    "amazon.in": "Amazon India",
    "amazon.com": "Amazon US",
    "flipkart.com": "Flipkart",
    "croma.com": "Croma",
    "reliancedigital.in": "Reliance Digital",
    "vijaysales.com": "Vijay Sales",
    "tatacliq.com": "Tata CLiQ",
    "shopatsc.com": "Sony Center India",
    "sony.co.in": "Sony India Official",
    "sony.com": "Sony Official",
    "bestbuy.com": "Best Buy",
    "walmart.com": "Walmart",
    "target.com": "Target",
    "apple.com": "Apple Official",
    "bhphotovideo.com": "B&H Photo",
    "newegg.com": "Newegg",
    "microcenter.com": "Micro Center",
}

_VERIFY_RANK = {
    "serper_shopping": 0,
    "json_ld": 1,
    "hydration_json": 2,
    "microdata": 3,
    "meta_og": 4,
    "page_text": 5,
    "search_snippet": 6,
}

_COMPARE_SPLIT_RX = re.compile(r"\b(?:vs\.?|versus|compared\s+to|or)\b", re.I)
_MD_TABLE_RX = re.compile(r"(?:^\|[^\n]+\|\n\|[\s:\-|]+\|\n(?:\|[^\n]+\|\n?)+)", re.M)
_SENT_SPLIT_RX = re.compile(r"(?:(?<=[.!?])\s+(?=[A-Z0-9₹$€])|\n+)")
_METRIC_HINT_RX = re.compile(
    r"(?:₹\s?[\d,]+|\$\s?[\d,]+|€\s?[\d,]+|\b\d+(?:\.\d+)?\s*(?:%|tokens/s|tok/s|ms|gb|tb|hours?|hrs?|mah|ghz|tflops|mmlu|gpqa|swe-bench|fid|bleu)\b)",
    re.I,
)


def canonical_merchant(merchant_or_url: str) -> str:
    raw = (merchant_or_url or "").strip().lower()
    dom = webtools.domain_of(raw) if "://" in raw else raw.removeprefix("www.")
    if dom in _MERCHANT_ALIASES:
        return _MERCHANT_ALIASES[dom]
    for k, v in _MERCHANT_ALIASES.items():
        if dom.endswith("." + k) or k in raw:
            return v
    return dom or "Unknown Store"


class RetailPriceIntelligence:
    """Accessory-aware, outlier-guarded merchant price triangulator for clean zero-key shopping."""

    @staticmethod
    def filter_and_rank(query: str, offers: list[dict], *, region: str = "") -> dict:
        if not offers:
            return {"offers": [], "dropped_accessories": 0, "dropped_outliers": 0, "summary": None}

        q_low = (query or "").lower()
        user_wants_accessory = bool(_ACCESSORY_RX.search(q_low))
        q_entities = se._extract_entities(query)
        model_nums = {float(m) for m in re.findall(r"\b(\d{3,5})\b", query or "")}

        cleaned: list[dict] = []
        dropped_acc = 0
        for o in offers:
            p = o.get("price")
            if p is None:
                continue
            try:
                pf = float(p)
            except (TypeError, ValueError):
                continue
            if pf <= 1.0:
                continue
            # Reject prices that exactly match a product model number (e.g. "1000" from WH-1000XM5) when low-confidence
            via = o.get("verified_via") or "page_text"
            if via in ("page_text", "search_snippet") and pf in model_nums and pf < 5000:
                continue
            title = str(o.get("title") or "")
            if not user_wants_accessory and _ACCESSORY_RX.search(title):
                dropped_acc += 1
                continue
            cur = str(o.get("currency") or "").upper()
            if not cur and region == "in":
                cur = "INR"
            elif not cur and region == "us":
                cur = "USD"
            merch = canonical_merchant(o.get("merchant") or o.get("url") or "")
            cleaned.append({
                **o,
                "price": round(pf, 2),
                "currency": cur,
                "merchant": merch,
                "verified_via": via,
                "confidence_rank": _VERIFY_RANK.get(via, 6),
            })

        if not cleaned:
            return {"offers": [], "dropped_accessories": dropped_acc, "dropped_outliers": 0, "summary": None}

        # Group by currency and apply median-cluster outlier guard per currency
        by_cur: dict[str, list[dict]] = {}
        for o in cleaned:
            by_cur.setdefault(o["currency"] or "UNK", []).append(o)

        kept: list[dict] = []
        dropped_out = 0
        for cur, group in by_cur.items():
            prices = [x["price"] for x in group]
            med = statistics.median(prices) if len(prices) >= 3 else 0.0
            for x in group:
                # Reject < 25% of median (accessories/EMI monthly installments!) or > 4.5x median (bundles/typos)
                if med > 0 and (x["price"] < med * 0.25 or x["price"] > med * 4.5):
                    dropped_out += 1
                    continue
                # Slight title-entity match score for tie-breaking
                tlow = (x.get("title") or "").lower()
                ent_hit = sum(1 for e in q_entities if e in tlow) / max(1, len(q_entities))
                x["entity_match"] = round(ent_hit, 2)
                kept.append(x)

        # Deduplicate by (merchant, currency, rounded price), keeping highest verification confidence
        best: dict[tuple[str, str, int], dict] = {}
        for x in kept:
            k = (x["merchant"], x["currency"], int(round(x["price"])))
            prev = best.get(k)
            if prev is None or x["confidence_rank"] < prev["confidence_rank"]:
                best[k] = x

        # Prefer target region currency first when region is explicit
        pref_cur = "INR" if region == "in" else ("USD" if region == "us" else "")
        ranked = sorted(
            best.values(),
            key=lambda x: (
                0 if (not pref_cur or x["currency"] == pref_cur) else 1,
                0 if x.get("in_stock") is not False else 1,
                0 if x["confidence_rank"] <= 4 else 1,  # structured offers ahead of snippet offers
                x["price"],
            ),
        )[:20]

        summary = None
        if ranked:
            primary_cur = ranked[0]["currency"]
            same_cur = [x["price"] for x in ranked if x["currency"] == primary_cur]
            lo, hi = min(same_cur), max(same_cur)
            med_p = round(statistics.median(same_cur), 2)
            summary = {
                "currency": primary_cur,
                "lowest": lo,
                "median": med_p,
                "highest": hi,
                "savings_vs_high": round(hi - lo, 2),
                "best_merchant": ranked[0]["merchant"],
                "best_url": ranked[0].get("url") or "",
                "best_via": ranked[0]["verified_via"],
                "merchants_seen": len({x["merchant"] for x in ranked}),
            }
        return {
            "offers": ranked,
            "dropped_accessories": dropped_acc,
            "dropped_outliers": dropped_out,
            "summary": summary,
        }


# ---------------------------------------------------------------- Structured Evidence Graph

class EvidenceGraph:
    """Extracts quantitative claims, structured Markdown tables, cross-source consensus & contradictions."""

    @staticmethod
    def build(query: str, kept_pages: list[dict]) -> dict:
        entities = se._extract_entities(query)
        claims: list[dict] = []
        tables: list[dict] = []
        # bucket normalized metric numbers across independent domains to detect consensus vs contradiction
        metric_buckets: dict[str, list[tuple[str, float, str]]] = {}

        for pg in kept_pages[:12]:
            dom = pg.get("domain") or webtools.domain_of(pg.get("url") or "")
            txt = pg.get("best_excerpt") or pg.get("text") or ""
            url = pg.get("url") or ""

            # 1) Harvest structured Markdown tables (specs, benchmarks, price comparisons)
            for tm in _MD_TABLE_RX.finditer(pg.get("text") or ""):
                tbl = tm.group(0).strip()
                if len(tbl) >= 30 and len(tables) < 6:
                    tables.append({"domain": dom, "url": url, "title": pg.get("title") or dom, "markdown": tbl[:1800]})

            # 2) Harvest concrete quantitative claims (decimal-safe sentence splitting so Qwen3.5 / 142.5 never split!)
            for raw_sent in _SENT_SPLIT_RX.split(txt):
                sent = " ".join(raw_sent.split()).strip(" -•|")
                if len(sent) < 18 or len(sent) > 240 or not _METRIC_HINT_RX.search(sent):
                    continue
                slo = sent.lower()
                ent_hits = sum(1 for e in entities if e in slo)
                if entities and ent_hits == 0:
                    continue
                claims.append({
                    "claim": sent,
                    "domain": dom,
                    "url": url,
                    "utility": float(pg.get("utility") or 0.5),
                    "entity_hits": ent_hits,
                })
                # Track numeric values with unit for consensus / contradiction check
                for num_m in re.finditer(r"(?:(₹|\$|€)\s*([\d,]+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(%|tokens/s|tok/s|gb|hours?|hrs?|ms))", sent, re.I):
                    if num_m.group(1):
                        unit = num_m.group(1)
                        val = float(num_m.group(2).replace(",", ""))
                    else:
                        unit = num_m.group(4).lower().rstrip("s")
                        val = float(num_m.group(3))
                    bkey = f"{unit}:{entities[0] if entities else 'metric'}"
                    metric_buckets.setdefault(bkey, []).append((dom, val, sent[:120]))

        # Deduplicate claims & detect consensus / contradictions
        uniq_claims: list[dict] = []
        seen_c: set[str] = set()
        for c in sorted(claims, key=lambda x: (-x["entity_hits"], -x["utility"])):
            k = " ".join(se._content_terms(c["claim"])[:6])
            if k and k not in seen_c:
                seen_c.add(k)
                uniq_claims.append(c)
            if len(uniq_claims) >= 14:
                break

        consensus: list[dict] = []
        contradictions: list[dict] = []
        for bkey, obs in metric_buckets.items():
            # Keep 1 observation per unique domain
            by_dom: dict[str, tuple[float, str]] = {}
            for dom, val, sent in obs:
                if dom not in by_dom:
                    by_dom[dom] = (val, sent)
            if len(by_dom) < 2:
                continue
            vals = [v for v, _ in by_dom.values()]
            lo, hi = min(vals), max(vals)
            unit = bkey.split(":", 1)[0]
            if lo > 0 and (hi / lo) <= 1.15:
                consensus.append({
                    "unit": unit,
                    "range": [lo, hi],
                    "domains": sorted(by_dom.keys()),
                    "note": f"{len(by_dom)} independent sources agree around {lo:g}–{hi:g} {unit}",
                })
            elif lo > 0 and (hi / lo) >= 1.60 and unit in ("₹", "$", "€", "%", "tokens/s", "tok/s"):
                contradictions.append({
                    "unit": unit,
                    "range": [lo, hi],
                    "domains": sorted(by_dom.keys()),
                    "note": f"Spread across sources ({lo:g} vs {hi:g} {unit}) — verify variant/config",
                })

        return {
            "claims": uniq_claims,
            "tables": tables,
            "consensus": consensus[:6],
            "contradictions": contradictions[:4],
        }


# ---------------------------------------------------------------- Autonomous Multi-Hop Search Agent

class AutonomousSearchAgent:
    """Autonomous multi-hop search agent of the future:
      Decompose -> Parallel Multi-Angle Wave 1 -> Evidence Gap Critic -> Surgical Wave 2 ->
      Retail Price Intelligence + Cross-Source Evidence Graph + Confidence Score.
    """

    def __init__(self, engine: se.SabhaSearchEngine):
        self.engine = engine

    @staticmethod
    def detect_region(query: str) -> str:
        q = (query or "").lower()
        if any(k in q for k in ("₹", "inr", "rs.", "rs ", "india", "flipkart", "croma", "amazon.in", "reliance digital", "bengaluru", "mumbai", "delhi")):
            return "in"
        if any(k in q for k in ("usd", "bestbuy", "walmart", "target", "usa", "us ")):
            return "us"
        return ""

    def plan_queries(self, goal: str, mode_hint: str = "") -> dict:
        """Decompose complex or multi-entity goals into 3-5 orthogonal high-recall search angles."""
        q = " ".join((goal or "").split())
        route = self.engine.head.route(q, mode_hint)
        intent = route["intent"]
        region = self.detect_region(q)
        base_terms = " ".join(se._content_terms(q)[:7]) or q[:80]

        # Multi-entity comparison detection ("X vs Y")
        vs_parts = [p.strip() for p in _COMPARE_SPLIT_RX.split(q) if len(p.strip()) >= 3]
        is_comparison = len(vs_parts) >= 2 and bool(_COMPARE_SPLIT_RX.search(q))

        angles: list[str] = [q[:140]]
        if is_comparison:
            for part in vs_parts[:3]:
                if intent == "shopping":
                    angles.append(f"{part[:60]} price {'India' if region == 'in' else 'best deal'} 2026")
                elif intent in ("ml_models", "research_paper"):
                    angles.append(f"{part[:60]} benchmark specs 2026")
                else:
                    angles.append(f"{part[:60]} review specs")
            angles.append(f"{base_terms} comparison table")
        elif intent == "shopping":
            if region == "in":
                angles.extend([
                    f"{base_terms} Amazon India Flipkart price",
                    f"{base_terms} Croma Reliance Digital deal",
                    f"{base_terms} lowest price sale 2026",
                ])
            else:
                angles.extend([
                    f"{base_terms} Amazon Best Buy Walmart price",
                    f"{base_terms} lowest price deal in stock",
                    f"{base_terms} review specs RTINGS",
                ])
        elif intent == "research_paper":
            angles.extend([
                f"{base_terms} arxiv paper",
                f"{base_terms} github implementation results",
                f"{base_terms} ablation limitations",
            ])
        elif intent == "ml_models":
            angles.extend([
                f"{base_terms} huggingface model card",
                f"{base_terms} vLLM benchmark tokens/s VRAM",
                f"{base_terms} github quantization",
            ])
        elif intent == "troubleshooting":
            angles.extend([
                f"{base_terms} github issue solved",
                f"{base_terms} stackoverflow fix",
            ])
        elif intent == "code_docs":
            angles.extend([
                f"{base_terms} official documentation example",
                f"{base_terms} github README",
            ])
        elif intent == "news_live":
            angles.extend([
                f"{base_terms} latest news 2026",
                f"{base_terms} official announcement",
            ])
        else:
            angles.extend([
                f"{base_terms} overview facts",
                f"{base_terms} detailed analysis 2026",
            ])

        # Deduplicate while preserving order
        deduped, seen = [], set()
        for a in angles:
            k = a.lower().strip()
            if k and k not in seen:
                seen.add(k)
                deduped.append(a)
        return {
            "route": route,
            "region": region,
            "is_comparison": is_comparison,
            "comparison_entities": vs_parts[:3] if is_comparison else [],
            "queries": deduped[:5],
        }

    def research(
        self,
        goal: str,
        *,
        mode_hint: str = "",
        max_hops: int = 2,
        target_sources: int = 8,
        on_step: Callable[[str], None] | None = None,
    ) -> dict:
        """Execute an autonomous multi-hop zero-key search mission and return a structured Evidence Dossier."""
        t0 = time.perf_counter()
        step = on_step or (lambda _msg: None)
        plan = self.plan_queries(goal, mode_hint=mode_hint)
        route = plan["route"]
        intent = route["intent"]
        region = plan["region"]
        queries_run: list[str] = list(plan["queries"])

        step(f"Wave 1: launching {len(queries_run)} parallel search angles ({intent})…")
        wave1 = self.engine.search_batch(
            queries_run,
            max_concurrency=min(6, len(queries_run)),
            mode_hint=mode_hint,
            target_good=4,
            max_fetch_total=6,
        )

        kept_by_url: dict[str, dict] = {}
        rejected_all: list[dict] = []
        raw_offers: list[dict] = []
        engines_used: set[str] = set()
        pre_dropped = 0
        hops = 1
        gaps_checked: list[str] = []

        def _fold(batch_res: list[dict]) -> None:
            nonlocal pre_dropped
            for r in batch_res:
                pre_dropped += int(r.get("pre_dropped") or 0)
                engines_used.update(r.get("engines") or [])
                raw_offers.extend(r.get("offers") or [])
                for pg in r.get("kept") or []:
                    nu = webtools.normalize_url(pg.get("url") or "") or pg.get("url") or ""
                    if not nu:
                        continue
                    raw_offers.extend(pg.get("offers") or [])
                    prev = kept_by_url.get(nu)
                    if prev is None or float(pg.get("utility") or 0) > float(prev.get("utility") or 0):
                        kept_by_url[nu] = pg
                rejected_all.extend(r.get("rejected") or [])

        _fold(wave1)

        # Autonomous Gap Critic -> surgical Wave 2 if coverage is thin or comparison entity missing
        if max_hops >= 2:
            followup: list[str] = []
            uniq_doms = {p.get("domain") for p in kept_by_url.values()}
            if len(uniq_doms) < min(4, target_sources):
                gaps_checked.append(f"Low domain diversity ({len(uniq_doms)} unique domains) -> expanding broad angle")
                followup.append(" ".join(se._content_terms(goal)[:5]) + " guide analysis")
            if intent == "shopping":
                price_intel_1 = RetailPriceIntelligence.filter_and_rank(goal, raw_offers, region=region)
                if len(price_intel_1["offers"]) < 2:
                    gaps_checked.append("Fewer than 2 verified merchant prices -> probing retail/deal trackers")
                    followup.append(f"{' '.join(se._content_terms(goal)[:5])} buy price offer {'INR India' if region == 'in' else 'USD'}")
            if plan["is_comparison"]:
                all_txt = " ".join((p.get("title") or "") + " " + (p.get("best_excerpt") or "")[:400] for p in kept_by_url.values()).lower()
                for ent in plan["comparison_entities"]:
                    key_tok = (se._extract_entities(ent) or [ent.lower()])[0]
                    if key_tok not in all_txt:
                        gaps_checked.append(f"Missing coverage for '{ent}' -> targeted follow-up")
                        followup.append(f"{ent} specs review benchmark 2026")

            if followup:
                hops = 2
                followup = followup[:3]
                queries_run.extend(followup)
                step(f"Wave 2 gap-fill: running {len(followup)} surgical follow-up queries…")
                wave2 = self.engine.search_batch(
                    followup,
                    max_concurrency=len(followup),
                    mode_hint=mode_hint,
                    target_good=3,
                    max_fetch_total=5,
                )
                _fold(wave2)

        kept_sorted = sorted(kept_by_url.values(), key=lambda x: -float(x.get("utility") or 0.0))[:target_sources]
        price_intel = RetailPriceIntelligence.filter_and_rank(goal, raw_offers, region=region)
        ev_graph = EvidenceGraph.build(goal, kept_sorted)

        # Confidence score [0, 100]: domain diversity + high-value ratio + consensus + structured offers
        hv_n = sum(1 for p in kept_sorted if p.get("verdict") == "high_value")
        uniq_doms_final = len({p.get("domain") for p in kept_sorted})
        conf = min(
            98,
            int(
                min(40, uniq_doms_final * 8)
                + min(30, hv_n * 8)
                + (15 if ev_graph["consensus"] else 5)
                + (13 if (intent == "shopping" and price_intel["offers"]) or ev_graph["tables"] or len(ev_graph["claims"]) >= 4 else 4)
                - (8 if ev_graph["contradictions"] else 0)
            ),
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        return {
            "engine": se.ENGINE_VERSION,
            "goal": goal,
            "intent": intent,
            "region": region,
            "is_comparison": plan["is_comparison"],
            "hops": hops,
            "queries_run": queries_run,
            "gaps_checked": gaps_checked,
            "confidence": max(0, conf),
            "price_intelligence": price_intel,
            "evidence_graph": ev_graph,
            "sources": [
                {
                    "title": p.get("title") or p.get("domain"),
                    "url": p.get("url"),
                    "domain": p.get("domain"),
                    "date": p.get("date") or "",
                    "utility": p.get("utility"),
                    "verdict": p.get("verdict"),
                    "via": p.get("via"),
                    "best_excerpt": (p.get("best_excerpt") or "")[:900],
                }
                for p in kept_sorted
            ],
            "audit": {
                "engines": sorted(engines_used),
                "kept_sources": len(kept_sorted),
                "high_value_sources": hv_n,
                "pre_dropped": pre_dropped,
                "post_rejected": len(rejected_all),
                "elapsed_ms": elapsed_ms,
            },
        }
