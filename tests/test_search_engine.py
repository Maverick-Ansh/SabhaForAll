"""Comprehensive unit & integration tests for Sabha's In-House Search Engine & Front-Head Decision Model."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sabha import search_engine as se

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name}" + (f"  ({detail})" if detail else ""))
        FAILS.append(name)


def run_tests() -> int:
    with tempfile.TemporaryDirectory(prefix="sabha_se_test_") as td:
        eng = se.SabhaSearchEngine(data_dir=td)

        # 1) Stage-0 Intent & Freshness Routing
        cases = [
            ("cheapest Sony WH-1000XM5 price in India", "shopping", "live"),
            ("I-JEPA world model arxiv paper ablation", "research_paper", "recent"),
            ("Qwen3.5 9B GGUF weights vLLM tokens/s benchmark", "ml_models", "recent"),
            ("CUDA out of memory RuntimeError PyTorch traceback fix", "troubleshooting", "evergreen"),
            ("aiohttp Python async server documentation github", "code_docs", "recent"),
            ("OpenAI breaking announcement today news", "news_live", "live"),
            ("who is Alan Turing history of", "factual_entity", "evergreen"),
        ]
        for q, exp_i, exp_f in cases:
            r = eng.head.route(q)
            check(f"route({exp_i}): {q[:36]}", r["intent"] == exp_i and r["freshness"] == exp_f,
                  f"got {r['intent']}/{r['freshness']}")

        # 2) Stage-1 Pre-Fetch Decision Head (spam, paywall, off-topic vs primary high-value)
        q_ml = "Qwen3.5 9B vLLM quantization benchmark"
        route_ml = eng.head.route(q_ml)
        cands = [
            {"title": "Qwen/Qwen3.5-9B-AWQ — Hugging Face", "url": "https://huggingface.co/Qwen/Qwen3.5-9B-AWQ",
             "domain": "huggingface.co", "snippet": "4-bit AWQ quantized Qwen3.5 9B weights tested on vLLM benchmark.",
             "date": "Mar 2026", "engines": ["huggingface", "ddg_lite"], "score": 0.11},
            {"title": "Best Qwen3.5 Pins on Pinterest", "url": "https://pinterest.com/pin/12345",
             "domain": "pinterest.com", "snippet": "Explore Qwen ideas on Pinterest.", "date": "", "engines": ["bing_web"], "score": 0.04},
            {"title": "AI Chips Surge on Wall Street", "url": "https://wsj.com/articles/ai-chips-123",
             "domain": "wsj.com", "snippet": "Subscriber exclusive Qwen3.5 and vLLM market news.", "date": "2026", "engines": ["news_rss"], "score": 0.06},
            {"title": "Best Banana Bread Recipe 2026", "url": "https://randomcook.example.com/banana-bread",
             "domain": "randomcook.example.com", "snippet": "Moist homemade banana bread with walnuts.", "date": "2026", "engines": ["ddg_lite"], "score": 0.05},
        ]
        tri = eng.head.triage_candidates(q_ml, route_ml, cands)
        fetch_doms = [c["domain"] for c in tri["to_fetch"]]
        drop_doms = [c["domain"] for c in tri["dropped"]]
        snip_doms = [c["domain"] for c in tri["snippet_only"]]
        check("stage1 pre-fetch: promotes huggingface primary source", "huggingface.co" in fetch_doms, str(fetch_doms))
        check("stage1 pre-fetch: drops pinterest login wall & off-topic recipe",
              "pinterest.com" in drop_doms and "randomcook.example.com" in drop_doms, str(drop_doms))
        check("stage1 pre-fetch: routes paywall wsj.com to snippet_only/drop",
              "wsj.com" in snip_doms or "wsj.com" in drop_doms, f"snip={snip_doms} drop={drop_doms}")

        # Neural head blend test
        neural = {1: {"action": "fetch", "score": 0.96, "reason": "official HF model weights"}}
        tri2 = eng.head.triage_candidates(q_ml, route_ml, cands, neural_decisions=neural)
        check("stage1 neural blend: preserves neural reason & boosts score",
              tri2["to_fetch"][0]["utility_pred"] > 0.8 and any("head:" in r for r in tri2["to_fetch"][0]["pre_reasons"]),
              str(tri2["to_fetch"][0]))

        # 3) Stage-2 Post-Fetch Content Utility Judge (all useless failure modes + good page + SimHash duplicate)
        good_text = (
            "Qwen3.5 9B AWQ quantization benchmark on vLLM 0.8 shows 142.5 tokens/s on a single L4 GPU "
            "and 78.4 tokens/s on Tesla T4 with 4-bit quantization. Memory usage drops from 18.2 GB to 6.1 GB "
            "while MMLU accuracy stays at 74.8% (within 0.3% of BF16). The vLLM Marlin kernel accelerates "
            "4-bit GEMM operations significantly during batched decoding of Qwen3.5 9B."
        ) * 2
        seen_h: list[int] = []

        v_bot = eng.head.judge_page(q_ml, route_ml, {
            "ok": True, "title": "Just a moment...", "text": "Checking if the site connection is secure. Verify you are human. Ray ID: 89abcdef123456. Enable JavaScript and cookies to continue.", "link_ratio": 0.1,
        }, seen_h)
        check("stage2 judge: rejects Cloudflare bot wall", v_bot["verdict"] == "useless" and v_bot["reason"] == "bot_challenge_or_js_wall", str(v_bot))

        v_pay = eng.head.judge_page(q_ml, route_ml, {
            "ok": True, "title": "Qwen3.5 Review", "text": "Qwen3.5 9B vLLM analysis. Subscribe to continue reading this article. Already a subscriber? Sign in to unlock full content. " * 3, "link_ratio": 0.15,
        }, seen_h)
        check("stage2 judge: rejects paywall teaser", v_pay["verdict"] == "useless" and v_pay["reason"] == "paywall_or_login_wall", str(v_pay))

        v_thin = eng.head.judge_page(q_ml, route_ml, {"ok": True, "title": "Empty", "text": "Loading...", "link_ratio": 0.0}, seen_h)
        check("stage2 judge: rejects thin/empty page", v_thin["verdict"] == "useless" and v_thin["reason"] == "thin_or_empty", str(v_thin))

        v_off = eng.head.judge_page(q_ml, route_ml, {
            "ok": True, "title": "Gardening Guide", "text": "Tomatoes need six hours of sunlight daily and well-drained soil rich in compost. Water deeply twice a week and prune suckers for larger fruit yields across summer harvests. " * 4, "link_ratio": 0.05,
        }, seen_h)
        check("stage2 judge: rejects off-topic mismatch", v_off["verdict"] == "useless" and v_off["reason"] == "off_topic_mismatch", str(v_off))

        v_good = eng.head.judge_page(q_ml, route_ml, {"ok": True, "title": "Qwen3.5 9B vLLM Benchmark", "text": good_text, "link_ratio": 0.08, "date": "Mar 2026"}, seen_h)
        check("stage2 judge: accepts dense verified evidence as high_value", v_good["verdict"] == "high_value" and v_good["utility"] >= 0.7, str(v_good))
        seen_h.append(v_good["simhash"])

        v_dup = eng.head.judge_page(q_ml, route_ml, {"ok": True, "title": "Mirror of Qwen3.5 Benchmark", "text": good_text + " Extra minor footer.", "link_ratio": 0.08}, seen_h)
        check("stage2 judge: rejects SimHash near-duplicate", v_dup["verdict"] == "useless" and v_dup["reason"] == "near_duplicate_content", str(v_dup))

        # 4) In-House Readability + SPA Hydration Extractor (__NEXT_DATA__ without Jina!)
        spa_html = """
        <html><head><title>Sony WH-1000XM5 Store</title>
        <script id="__NEXT_DATA__" type="application/json">
        {"props":{"pageProps":{"product":{"title":"Sony WH-1000XM5 Wireless Headphones","sellingPrice":"₹24,990","currency":"INR","inStock":true,
        "description":"Industry-leading noise cancellation headphones with 30-hour battery life, multipoint Bluetooth, and eight microphones for crystal-clear calls."}}}}
        </script></head>
        <body><nav class="navbar">Home Shop Cart Login</nav><div id="__next">Loading...</div></body></html>
        """
        ex = se.extract_main_content(spa_html, "https://store.example.in/sony-xm5")
        check("in-house hydration: rescues price & description from __NEXT_DATA__",
              ex["via"] == "inhouse_hydration" and len(ex["offers"]) >= 1 and ex["offers"][0]["price"] == 24990.0 and "30-hour battery" in ex["text"],
              str(ex))

        # 5) Query-Aware BM25 Passage Slicer (finds needle buried deep in long document)
        long_doc = "\n\n".join(
            [f"Background section {i}: General overview of company milestones and administrative announcements." * 3 for i in range(12)]
            + ["Deep benchmark table: Qwen3.5 9B AWQ achieves 142.5 tokens/s on vLLM 0.8 with 74.8% MMLU accuracy and only 6.1 GB VRAM."]
            + [f"Appendix note {i}: Legal disclaimers and licensing footnotes for archival purposes." * 3 for i in range(6)]
        )
        sliced = se.extract_best_passages(q_ml, long_doc, max_chars=900)
        check("BM25 passage slicer: surfaces buried answer from deep inside long page",
              "142.5 tokens/s" in sliced and "74.8% MMLU" in sliced, repr(sliced[:200]))

        # 6) Persistent SQLite FTS5 Local Search Index + Learned Domain Reputation
        eng.index.upsert_page({
            "url": "https://huggingface.co/Qwen/Qwen3.5-9B-AWQ",
            "domain": "huggingface.co",
            "title": "Qwen3.5 9B AWQ vLLM Benchmark",
            "date": "Mar 2026",
            "text": good_text,
            "offers": [],
        }, utility=0.91, simhash_val=v_good["simhash"])
        fts_hits = eng.index.search_fts("Qwen3.5 vLLM Marlin benchmark", limit=5)
        check("local FTS5 index: retrieves indexed page via BM25", len(fts_hits) == 1 and fts_hits[0]["domain"] == "huggingface.co", str(fts_hits))

        # Record 3 useless hits on a bad domain -> learned domain reputation lowers Stage-1 score
        for _ in range(3):
            eng.index.record_domain("flaky-blog.example.com", "useless", 0.05, latency_ms=900, reason="bot_challenge_or_js_wall")
        learned_p, meta_p = eng.index.domain_prior("flaky-blog.example.com")
        check("domain reputation learning: penalizes repeat useless domain",
              learned_p is not None and learned_p < 0.30 and meta_p["useless_rate"] == 1.0, f"{learned_p} {meta_p}")

        # 7) Provider Circuit Breaker
        for _ in range(3):
            eng.health.record("ddg_lite", False, 1200, 0)
        check("circuit breaker: opens after 3 consecutive failures", not eng.health.allow("ddg_lite"))
        eng.health.record("bing_web", True, 310, 6)
        check("circuit breaker: keeps healthy provider open", eng.health.allow("bing_web"))

        # 8) Adaptive Backfill when first 2 fetched URLs return useless bot/paywall pages
        fake_pages = {
            "https://botwall.example.com/a": {"url": "https://botwall.example.com/a", "domain": "botwall.example.com", "title": "Just a moment...", "text": "Verify you are human Cloudflare challenge enable JavaScript.", "offers": [], "link_ratio": 0.0, "via": "inhouse_dom", "latency_ms": 120, "ok": True},
            "https://paywall.example.com/b": {"url": "https://paywall.example.com/b", "domain": "paywall.example.com", "title": "Locked", "text": "Subscribe to continue reading this article. Already a subscriber? Sign in.", "offers": [], "link_ratio": 0.0, "via": "inhouse_dom", "latency_ms": 140, "ok": True},
            "https://good1.example.com/c": {"url": "https://good1.example.com/c", "domain": "good1.example.com", "title": "Qwen3.5 vLLM Guide", "text": good_text, "offers": [], "link_ratio": 0.05, "via": "inhouse_main", "latency_ms": 180, "ok": True},
            "https://good2.example.com/d": {"url": "https://good2.example.com/d", "domain": "good2.example.com", "title": "Qwen3.5 AWQ Notes", "text": good_text.replace("142.5", "139.2").replace("Marlin", "ExLlamaV2") + " Additional throughput analysis on RTX 4090 and H100 GPUs for Qwen3.5 9B quantization.", "offers": [], "link_ratio": 0.06, "via": "inhouse_main", "latency_ms": 190, "ok": True},
        }
        queue = [
            {"url": u, "domain": p["domain"], "title": p["title"], "snippet": "", "engines": ["ddg_lite"], "pre_reasons": []}
            for u, p in fake_pages.items()
        ]
        with mock.patch.object(se, "fetch_and_extract", side_effect=lambda u, **kw: fake_pages[u]):
            bf = eng.fetch_and_judge_with_backfill(q_ml, route_ml, queue, target_good=2, max_fetch_total=4)
        check("adaptive backfill: rejects 2 useless pages & backfills 2 high-value pages",
              len(bf["rejected"]) == 2 and len(bf["kept"]) == 2 and all(p["verdict"] in ("high_value", "usable") for p in bf["kept"]),
              f"kept={len(bf['kept'])} rej={len(bf['rejected'])}")

        # 9) Engine status snapshot
        st = eng.status()
        check("engine status: reports indexed pages & tracked domains",
              st["zero_key"] is True and st["index"]["indexed_pages"] >= 1 and st["index"]["tracked_domains"] >= 3,
              json.dumps(st))

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(run_tests())
