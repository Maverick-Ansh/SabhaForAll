"""Comprehensive unit & integration tests for Sabha's Million-Scale In-House Search Engine v2."""
from __future__ import annotations

import contextlib
import gzip
import json
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
        eng = se.SabhaSearchEngine(data_dir=td, max_pages=250, max_db_mb=32.0, cache_entries=256)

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

        neural = {1: {"action": "fetch", "score": 0.96, "reason": "official HF model weights"}}
        tri2 = eng.head.triage_candidates(q_ml, route_ml, cands, neural_decisions=neural)
        check("stage1 neural blend: preserves neural reason & boosts score",
              tri2["to_fetch"][0]["utility_pred"] > 0.8 and any("head:" in r for r in tri2["to_fetch"][0]["pre_reasons"]),
              str(tri2["to_fetch"][0]))

        # 3) Stage-2 Post-Fetch Content Utility Judge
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

        # 4) In-House Readability + SPA Hydration + Code Block Preservation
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

        code_html = "<html><body><main><h1>vLLM Fix</h1><p>Set GPU memory utilization to avoid CUDA OOM crashes on Tesla T4 GPUs when serving 9B models.</p><pre><code>vllm serve Qwen/Qwen3.5-9B --gpu-memory-utilization 0.85</code></pre></main></body></html>"
        ex_code = se.extract_main_content(code_html, "https://docs.vllm.ai/fix")
        check("readability v2: preserves fenced code blocks", "```" in ex_code["text"] and "--gpu-memory-utilization 0.85" in ex_code["text"], repr(ex_code["text"]))

        # 5) MMR Query-Aware BM25 Passage Slicer (diversity + buried needle)
        long_doc = "\n\n".join(
            [f"Background section {i}: General overview of company milestones and administrative announcements." * 3 for i in range(10)]
            + [
                "Deep benchmark table: Qwen3.5 9B AWQ achieves 142.5 tokens/s on vLLM 0.8 with 74.8% MMLU accuracy and only 6.1 GB VRAM.",
                "Deep benchmark table: Qwen3.5 9B AWQ achieves 142.5 tokens/s on vLLM 0.8 with 74.8% MMLU accuracy and only 6.1 GB VRAM. (repeated copy)",
                "Deployment memory note: Quantization using Marlin 4-bit GEMM cuts Tesla T4 latency to 12.8 ms/token while keeping context at 32768 tokens.",
            ]
            + [f"Appendix note {i}: Legal disclaimers and licensing footnotes for archival purposes." * 3 for i in range(6)]
        )
        sliced = se.extract_best_passages(q_ml, long_doc, max_chars=950)
        check("BM25+MMR passage slicer: surfaces buried answer & complementary facts",
              "142.5 tokens/s" in sliced and "Marlin 4-bit GEMM" in sliced, repr(sliced[:300]))

        # IDF + proximity superiority check
        sc_exact = se.bm25_score(["qwen3.5", "vllm", "model"], "qwen3.5 vllm quantization benchmark on GPU")
        sc_generic = se.bm25_score(["qwen3.5", "vllm", "model"], "model model model system guide overview")
        check("IDF+proximity BM25: ranks specific entity match far above generic word spam", sc_exact > sc_generic * 2.0, f"{sc_exact} vs {sc_generic}")

        # 6) Persistent SQLite FTS5 v2 Index + O(1) LSH Dedup + Intent-Aware Domain Reputation
        eng.index.upsert_page({
            "url": "https://huggingface.co/Qwen/Qwen3.5-9B-AWQ",
            "domain": "huggingface.co",
            "title": "Qwen3.5 9B AWQ vLLM Benchmark",
            "date": "Mar 2026",
            "text": good_text,
            "offers": [],
        }, utility=0.91, simhash_val=v_good["simhash"])
        fts_hits = eng.index.search_fts("Qwen3.5 vLLM Marlin benchmark", limit=5)
        check("local FTS5 v2 index: retrieves zlib-compressed page via BM25", len(fts_hits) == 1 and fts_hits[0]["domain"] == "huggingface.co", str(fts_hits))

        # Re-upserting same URL updates cleanly via O(log N) rowid without duplicating rows
        eng.index.upsert_page({
            "url": "https://huggingface.co/Qwen/Qwen3.5-9B-AWQ",
            "domain": "huggingface.co",
            "title": "Qwen3.5 9B AWQ vLLM Benchmark Updated",
            "date": "Mar 2026",
            "text": good_text + " Updated 2026 Marlin numbers.",
            "offers": [],
        }, utility=0.94, simhash_val=v_good["simhash"])
        fts_hits2 = eng.index.search_fts("Qwen3.5 vLLM Marlin benchmark", limit=5)
        check("local FTS5 v2 index: O(log N) rowid upsert leaves single updated row",
              len(fts_hits2) == 1 and "Updated" in fts_hits2[0]["title"], str(fts_hits2))

        # O(1) 4-band LSH near-duplicate detection across corpus
        check("LSH 4-band dedup: detects near-duplicate in O(1)",
              eng.index.has_near_duplicate(v_dup["simhash"], max_hamming=6, exclude_url_norm="https://mirror.example.com/copy"))

        # Intent-aware domain reputation learning + O(1) cache
        for _ in range(3):
            eng.index.record_domain("flaky-blog.example.com", "useless", 0.05, latency_ms=900, reason="bot_challenge_or_js_wall", intent="ml_models")
        learned_p, meta_p = eng.index.domain_prior("flaky-blog.example.com", intent="ml_models")
        check("domain reputation learning: penalizes repeat useless domain",
              learned_p is not None and learned_p < 0.30 and meta_p["useless_rate"] == 1.0, f"{learned_p} {meta_p}")

        for _ in range(4):
            eng.index.record_domain("mixed-forum.example.com", "high_value", 0.88, intent="troubleshooting")
            eng.index.record_domain("mixed-forum.example.com", "useless", 0.12, intent="research_paper")
        p_tr, _ = eng.index.domain_prior("mixed-forum.example.com", intent="troubleshooting")
        p_rp, _ = eng.index.domain_prior("mixed-forum.example.com", intent="research_paper")
        check("intent-aware domain reputation: separates troubleshooting vs research_paper yield",
              p_tr is not None and p_rp is not None and p_tr > p_rp + 0.25, f"tr={p_tr} rp={p_rp}")

        # 7) Provider Circuit Breaker v2 (empty_ok vs failures vs 429 exponential backoff)
        for _ in range(5):
            eng.health.record("huggingface", True, 120, 0)  # empty_ok must NOT open circuit!
        check("circuit breaker v2: empty 0-hit response does NOT open circuit", eng.health.allow("huggingface"))

        for _ in range(3):
            eng.health.record("ddg_lite", False, 1200, 0)
        check("circuit breaker: opens after 3 consecutive failures", not eng.health.allow("ddg_lite"))
        eng.health.record("bing_web", True, 310, 6)
        check("circuit breaker: keeps healthy provider open", eng.health.allow("bing_web"))

        eng.health.record("github", False, 400, 0, status_code=429, retry_after=120.0)
        snap_gh = eng.health.snapshot()["github"]
        check("circuit breaker v2: HTTP 429 opens circuit immediately with Retry-After",
              snap_gh["circuit_open"] and snap_gh["rate_limited"] == 1 and snap_gh["cooldown_rem_s"] >= 100, str(snap_gh))

        # 8) Token Bucket Rate Limiter
        tb = se.TokenBucketLimiter({"test_prov": (1.0, 3.0)})
        acqs = [tb.try_acquire("test_prov") for _ in range(5)]
        check("token bucket: allows burst of 3 then throttles cleanly", acqs == [True, True, True, False, False], str(acqs))

        # 9) Scan-Resistant 2-Tier SLRU Bounded TTL Cache & Single-Flight Coalescing
        cache = se.BoundedTTLCache(max_entries=64)
        cache.set("hot_key", "HOT", ttl_s=60.0)
        cache.get("hot_key")  # 2nd touch promotes hot_key to Protected tier
        for i in range(120):
            cache.set(f"k{i}", i, ttl_s=60.0)
        check("bounded SLRU TTL cache: enforces ceiling & protects hot keys from long-tail scan flood",
              len(cache) <= 64 and cache.evictions > 50 and cache.get("hot_key") == "HOT", str(cache.stats()))

        sf = se.SingleFlight()
        calls = {"n": 0}
        def slow_fn():
            calls["n"] += 1
            time.sleep(0.05)
            return "shared_result"
        with ThreadPoolExecutor(max_workers=12) as ex_sf:
            res_sf = list(ex_sf.map(lambda _: sf.do("same_key", slow_fn), range(12)))
        check("single-flight coalescer: 12 concurrent callers trigger exactly 1 execution",
              calls["n"] == 1 and all(r == "shared_result" for r in res_sf) and sf.coalesced_calls == 11,
              f"calls={calls['n']} sf={sf.stats()}")

        # 10) Security: SSRF Guard & Gzip-Bomb Streaming Cap
        check("SSRF guard: blocks loopback, RFC1918 & cloud metadata IPs",
              not se._is_safe_url("http://127.0.0.1:8787/api")[0]
              and not se._is_safe_url("http://169.254.169.254/latest/meta-data/")[0]
              and not se._is_safe_url("http://10.0.0.1/admin")[0]
              and not se._is_safe_url("file:///etc/passwd")[0]
              and se._is_safe_url("https://arxiv.org/abs/1706.03762")[0])

        # 10 MB of zeros compresses to ~10 KB -> bounded decompressor must cap at max_out!
        bomb = gzip.compress(b"A" * 5_000_000)
        decompressed = se._bounded_decompress(bomb, "gzip", max_out=250_000)
        check("gzip-bomb guard: caps decompressed output at max_out", len(decompressed) == 250_000, str(len(decompressed)))

        # 11) Bounded SQLite Eviction Test (verifies disk/row count stays bounded)
        ev_eng = se.SabhaSearchEngine(data_dir=Path(td) / "evict_test", max_pages=200, max_db_mb=16.0)
        for i in range(320):
            ev_eng.index.upsert_page({
                "url": f"https://example.org/doc/{i}",
                "domain": "example.org",
                "title": f"Document {i} about Qwen3.5",
                "date": "2026",
                "text": (f"Unique document {i} content with concrete benchmark details and Qwen3.5 numbers. " * 6),
                "offers": [],
            }, utility=0.5 + (i % 5) * 0.1, simhash_val=i + 1)
        st_ev = ev_eng.index.stats()
        check("bounded SQLite index: auto-evicts excess pages below ceiling",
              st_ev["indexed_pages"] <= 264 and st_ev["evictions"] >= 50, str(st_ev))
        ev_eng.index.close()

        # 12) Online Head Calibrator learning test
        cal = se.OnlineHeadCalibrator()
        good_f = (0.9, 0.9, 0.8, 1.0, 0.15, 0.08, 0.14, 0.0)
        bad_f = (0.1, 0.2, 0.1, 0.4, 0.0, -0.1, 0.0, -0.22)
        for _ in range(40):
            cal.observe(good_f, 0.75, 0.92, True)
            cal.observe(bad_f, 0.30, 0.08, False)
        p_good = cal.predict(good_f, 0.70)
        p_bad = cal.predict(bad_f, 0.35)
        check("online head calibrator: learns separation & tracks precision/Brier",
              p_good > p_bad + 0.35 and cal.stats()["updates"] == 80 and cal.stats()["precision"] == 1.0,
              f"good={p_good} bad={p_bad} stats={cal.stats()}")

        # 13) Adaptive Backfill when first 2 fetched URLs return useless bot/paywall pages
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

        # 14) v1 -> v2 transparent SQLite schema migration test
        mig_dir = Path(td) / "mig_test"
        mig_dir.mkdir(parents=True, exist_ok=True)
        mig_db = mig_dir / "search_index.sqlite"
        with contextlib.closing(sqlite3.connect(str(mig_db))) as c:
            with c:
                c.execute("CREATE TABLE pages (url_norm TEXT PRIMARY KEY, url TEXT, domain TEXT, title TEXT, date TEXT, content TEXT, snippet TEXT, offers_json TEXT, utility REAL, simhash TEXT, fetched_ts REAL)")
                c.execute("CREATE VIRTUAL TABLE pages_fts USING fts5(url_norm UNINDEXED, title, content, domain)")
                c.execute("INSERT INTO pages VALUES ('https://arxiv.org/abs/1706.03762','https://arxiv.org/abs/1706.03762','arxiv.org','Attention Is All You Need','2017',?,'Transformer paper','[]',0.92,'12345',?)",
                          ("Attention Is All You Need introduces the Transformer architecture based solely on self-attention mechanisms without recurrence or convolution. " * 3, time.time()))
        mig_idx = se.LocalSearchIndex(mig_db)
        mig_hits = mig_idx.search_fts("Transformer self-attention", limit=5)
        check("v1->v2 SQLite migration: preserves legacy indexed pages seamlessly",
              len(mig_hits) == 1 and "Attention" in mig_hits[0]["title"], str(mig_hits))
        mig_idx.close()

        # 15) v3 Billion-Scale Upgrades: Sharded Index, Canonical Semantic Cache, Negative Cache, Markdown Tables & Retail/Agent
        from sabha import search_agent as sa

        check("canonical semantic key: collapses word-order & punctuation paraphrases",
              se.canonical_query_key("cheapest Sony WH-1000XM5 price in India?")
              == se.canonical_query_key("India price Sony WH-1000XM5 cheapest"))

        sh_idx = se.ShardedSearchIndex(Path(td) / "sharded_test", num_shards=4, max_pages=800, max_db_mb=64.0)
        for i in range(40):
            sh_idx.upsert_page({
                "url": f"https://shard-test.org/item/{i}",
                "domain": "shard-test.org",
                "title": f"Sharded Item {i} Qwen3.5",
                "date": "2026",
                "text": f"Sharded index entry {i} benchmarking Qwen3.5 quantization latency and throughput across 4 WAL shards. " * 3,
                "offers": [],
            }, utility=0.82, simhash_val=1000 + i)
        sh_hits = sh_idx.search_fts("Qwen3.5 quantization shards", limit=6)
        sh_st = sh_idx.stats()
        check("4-shard FTS5 index: routes writes & merges search hits across shards",
              sh_st["shards"] == 4 and sh_st["indexed_pages"] == 40 and len(sh_hits) == 6, str(sh_st))
        sh_idx.close()

        nc = se.NegativeURLCache(max_entries=128)
        nc.mark_blocked("https://blocked.example.com/item", "HTTP 503")
        check("negative URL cache: remembers blocked URL in O(1)",
              nc.is_blocked("https://blocked.example.com/item") == "HTTP 503" and nc.stats()["blocked_skips"] == 1)

        tbl_html = "<html><body><main><h1>Specs</h1><table><tr><th>Model</th><th>Tokens/s</th><th>VRAM</th></tr><tr><td>Qwen3.5 9B</td><td>142.5</td><td>6.1 GB</td></tr></table></main></body></html>"
        ex_tbl = se.extract_main_content(tbl_html, "https://bench.example.org/specs")
        check("readability v3: converts HTML tables to clean Markdown tables",
              "| Model | Tokens/s | VRAM |" in ex_tbl["text"] and "| --- | --- | --- |" in ex_tbl["text"], repr(ex_tbl["text"]))

        micro_html = '<html><head><title>Sony WH-1000XM5</title><meta property="product:price:amount" content="23990"><meta property="product:price:currency" content="INR"></head><body><main><p>Sony WH-1000XM5 wireless noise cancelling headphones with 30h battery.</p></main></body></html>'
        ex_mic = se.extract_main_content(micro_html, "https://store.example.in/xm5")
        check("microdata extractor: captures product:price:amount offer",
              len(ex_mic["offers"]) >= 1 and ex_mic["offers"][0]["price"] == 23990.0 and ex_mic["offers"][0]["currency"] == "INR",
              str(ex_mic["offers"]))

        sn_offs = se.extract_snippet_offers("Sony WH-1000XM5 — Amazon.in", "Buy Sony WH-1000XM5 at ₹24,990 with free delivery.", "https://www.amazon.in/dp/B09XS7JWHH")
        check("snippet offer harvester: extracts Amazon.in price from search snippet",
              len(sn_offs) >= 1 and sn_offs[0]["price"] == 24990.0 and sn_offs[0]["verified_via"] == "search_snippet", str(sn_offs))

        # RetailPriceIntelligence: accessory & median-outlier rejection
        raw_shop_offers = [
            {"title": "Replacement Ear Pads for Sony WH-1000XM5", "merchant": "amazon.in", "price": 799, "currency": "INR", "verified_via": "json_ld", "url": "https://amazon.in/dp/pad"},
            {"title": "Sony WH-1000XM5 EMI Monthly", "merchant": "flipkart.com", "price": 2100, "currency": "INR", "verified_via": "page_text", "url": "https://flipkart.com/emi"},
            {"title": "Sony WH-1000XM5 Wireless Headphones", "merchant": "amazon.in", "price": 24990, "currency": "INR", "verified_via": "json_ld", "url": "https://amazon.in/dp/xm5"},
            {"title": "Sony WH-1000XM5 Black", "merchant": "croma.com", "price": 26990, "currency": "INR", "verified_via": "hydration_json", "url": "https://croma.com/xm5"},
            {"title": "Sony WH-1000XM5 Silver", "merchant": "flipkart.com", "price": 25490, "currency": "INR", "verified_via": "search_snippet", "url": "https://flipkart.com/xm5"},
        ]
        pi = sa.RetailPriceIntelligence.filter_and_rank("cheapest Sony WH-1000XM5 price in India", raw_shop_offers, region="in")
        check("retail price intelligence: drops earpads accessory & EMI outlier, ranks lowest verified",
              pi["dropped_accessories"] == 1 and pi["dropped_outliers"] == 1 and len(pi["offers"]) == 3
              and pi["summary"]["lowest"] == 24990.0 and pi["summary"]["best_merchant"] == "Amazon India",
              str(pi))

        # EvidenceGraph consensus & contradiction detector
        ev = sa.EvidenceGraph.build("Qwen3.5 9B vLLM tokens/s", [
            {"domain": "huggingface.co", "url": "https://huggingface.co/q", "title": "HF", "utility": 0.9,
             "text": "| Model | TPS |\n| --- | --- |\n| Qwen3.5 9B | 142.5 |\n\nQwen3.5 9B reaches 142.5 tokens/s on L4 GPU.",
             "best_excerpt": "Qwen3.5 9B reaches 142.5 tokens/s on L4 GPU."},
            {"domain": "github.com", "url": "https://github.com/q", "title": "GH", "utility": 0.85,
             "text": "Qwen3.5 9B hits 145.0 tokens/s on L4 with vLLM AWQ.",
             "best_excerpt": "Qwen3.5 9B hits 145.0 tokens/s on L4 with vLLM AWQ."},
        ])
        check("evidence graph: extracts Markdown tables & detects multi-source consensus",
              len(ev["tables"]) == 1 and len(ev["consensus"]) >= 1 and len(ev["claims"]) >= 2, str(ev))

        # AutonomousSearchAgent comparison planner
        agent = sa.AutonomousSearchAgent(eng)
        cmp_plan = agent.plan_queries("Sony WH-1000XM5 vs Bose QC Ultra price India")
        check("autonomous agent planner: decomposes X vs Y comparison into orthogonal angles",
              cmp_plan["is_comparison"] and len(cmp_plan["queries"]) >= 4 and cmp_plan["region"] == "in", str(cmp_plan))

        # 16) Engine status snapshot (v3 telemetry)
        st = eng.status()
        check("engine status v3: reports sharded cache, negative_urls, single-flight, online head, telemetry & index",
              st["engine"] == se.ENGINE_VERSION
              and st["zero_key"] is True
              and "negative_urls" in st["cache"] and st["cache"]["query_l1"]["stripes"] == 16
              and "single_flight" in st and "online_head" in st and "telemetry" in st
              and st["index"]["indexed_pages"] >= 1 and st["index"]["tracked_domains"] >= 3,
              json.dumps(st)[:300])

        eng.index.close()

    print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(run_tests())
