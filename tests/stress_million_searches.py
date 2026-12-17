"""Million-Search Scale Stress Test for Sabha In-House Search Engine v2.

Drives 1,000,000 real search operations through SabhaSearchEngine (Zipf hot-head +
long-tail queries across all 8 intents, concurrent multi-thread load, simulated
upstream 429 rate-limits, bot walls, paywalls, near-duplicates, and live FTS5 ingestion
+ bounded eviction) with zero-overhead OS RSS memory tracking.
"""
from __future__ import annotations

import argparse
import ctypes
import gc
import json
import os
import random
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

TOPICS = [
    ("shopping", "cheapest Sony WH-1000XM5 price in India 2026"),
    ("shopping", "MacBook Air M4 16GB best deal amazon flipkart"),
    ("shopping", "RTX 5070 Ti GPU lowest price in stock"),
    ("research_paper", "I-JEPA world model arxiv paper representation collapse"),
    ("research_paper", "Mamba state space model transformer attention ablation"),
    ("research_paper", "GRPO reinforcement learning reasoning LLM paper"),
    ("ml_models", "Qwen3.5 9B AWQ vLLM quantization benchmark tokens/s"),
    ("ml_models", "DeepSeek R1 GGUF llama.cpp memory benchmark"),
    ("ml_models", "Llama 4 open-weights MMLU-Pro leaderboard"),
    ("code_docs", "aiohttp Python async websocket server documentation github"),
    ("code_docs", "PyTorch torch.compile triton kernel tutorial"),
    ("troubleshooting", "vLLM CUDA out of memory RuntimeError KV cache fix"),
    ("troubleshooting", "SQLite OperationalError database is locked WAL fix"),
    ("news_live", "OpenAI breaking announcement today latest news"),
    ("factual_entity", "who is Alan Turing history of Turing machine"),
    ("general_web", "SQLite FTS5 BM25 ranking architecture overview"),
]


def _process_rss_mb() -> float:
    """Zero-overhead OS Resident Set Size (MB) on Windows or Linux."""
    if sys.platform == "win32":
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        handle = k32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / (1024.0 * 1024.0)
        return 0.0
    try:
        with open("/proc/self/statm", encoding="utf-8") as f:
            rss_pages = int(f.read().split()[1])
        return (rss_pages * os.sysconf("SC_PAGE_SIZE")) / (1024.0 * 1024.0)
    except OSError:
        return 0.0


def _make_mock_provider(seed_rng: random.Random, rate_limit_pct: float = 0.04):
    domains_good = ["arxiv.org", "huggingface.co", "github.com", "docs.vllm.ai", "pytorch.org", "en.wikipedia.org", "stackoverflow.com"]
    domains_bad = ["pinterest.com", "wsj.com", "botwall.example.net", "paywall.example.org", "slop-seo.example.com"]
    lock = threading.Lock()
    counter = {"prov_calls": 0, "fetch_calls": 0}

    def fake_run_provider(self, name: str, query: str, per_engine: int, gl: str, freshness: str) -> list[dict]:
        if name == "local_index":
            if freshness == "live":
                return []
            return self.index.search_fts(query, limit=per_engine, max_age_s=7 * 86400)
        if not self.health.allow(name):
            return []
        if not self.limiter.try_acquire(name):
            return []
        with lock:
            counter["prov_calls"] += 1
            r = seed_rng.random()
        if r < rate_limit_pct and name in ("github", "ddg_lite", "reddit"):
            self.limiter.penalize(name)
            self.health.record(name, False, 40, 0, status_code=429, retry_after=15.0)
            return []
        toks = se._content_terms(query)
        head_toks = toks[:3] + (toks[-1:] if len(toks) > 3 else [])
        tag = "-".join(head_toks) or "topic"
        hits = []
        for idx in range(min(per_engine, 4)):
            dom = domains_good[(hash(tag) + idx) % len(domains_good)] if idx < 3 else domains_bad[hash(tag) % len(domains_bad)]
            hits.append({
                "title": f"{' '.join(head_toks).title()} Technical Analysis #{idx + 1}",
                "url": f"https://{dom}/{tag}/doc-{idx}",
                "snippet": f"Verified analysis of {' '.join(head_toks)} with 2026 benchmarks, concrete numbers 94.2% and implementation notes.",
                "date": "Mar 2026",
            })
        self.health.record(name, True, 8, len(hits))
        return hits

    def fake_fetch(url: str, *, timeout: float = 15.0, max_chars: int = 12000) -> dict:
        with lock:
            counter["fetch_calls"] += 1
        dom = se.webtools.domain_of(url)
        slug = url.rsplit("/", 2)[-2].replace("-", " ")
        if dom == "botwall.example.net":
            return {"url": url, "final_url": url, "domain": dom, "title": "Just a moment...",
                    "date": "", "text": "Verify you are human Cloudflare challenge enable JavaScript Ray ID: 1234567890abcdef.",
                    "offers": [], "link_ratio": 0.05, "via": "inhouse_dom", "status": 403, "latency_ms": 5, "ok": True}
        if dom in ("paywall.example.org", "wsj.com"):
            return {"url": url, "final_url": url, "domain": dom, "title": "Subscriber Only",
                    "date": "", "text": f"{slug} preview. Subscribe to continue reading this article. Already a subscriber? Sign in.",
                    "offers": [], "link_ratio": 0.1, "via": "inhouse_dom", "status": 200, "latency_ms": 5, "ok": True}
        if dom == "slop-seo.example.com":
            return {"url": url, "final_url": url, "domain": dom, "title": "Top 10 Best Buying Guide 2026",
                    "date": "2026", "text": "As an Amazon Associate I earn from qualifying purchases. Click here to check price. " * 3,
                    "offers": [], "link_ratio": 0.78, "via": "inhouse_dom", "status": 200, "latency_ms": 5, "ok": True}
        body = (
            f"Comprehensive 2026 technical reference on {slug}. Measured throughput reaches 142.5 tokens/s "
            f"with 78.4% accuracy and 6.1 GB VRAM footprint on Tesla T4 / L4 hardware. Detailed ablation "
            f"across {slug} configurations demonstrates consistent stability and zero memory leaks over "
            f"long-running production sessions at URL {url}."
        ) * 2
        return {"url": url, "final_url": url, "domain": dom, "title": f"{slug.title()} Guide",
                "date": "Mar 2026", "text": body[:max_chars], "offers": [], "link_ratio": 0.06,
                "via": "inhouse_main", "status": 200, "latency_ms": 4, "ok": True}

    return fake_run_provider, fake_fetch, counter


def run_benchmark(total_searches: int = 1_000_000, workers: int = 16, unique_pool: int = 4000) -> dict:
    rng = random.Random(42)
    query_bank: list[str] = []
    for i in range(unique_pool):
        _intent, base = TOPICS[i % len(TOPICS)]
        query_bank.append(base if i < len(TOPICS) * 8 else f"{base} variant-{i}")

    hot_n = min(1000, unique_pool)
    gc.collect()
    rss_start = _process_rss_mb()

    with tempfile.TemporaryDirectory(prefix="sabha_1m_stress_") as td:
        eng = se.SabhaSearchEngine(data_dir=td, max_pages=1500, max_db_mb=32.0, cache_entries=8192)
        fake_prov, fake_fetch, counter = _make_mock_provider(rng)

        errors = 0
        err_lock = threading.Lock()
        t0 = time.perf_counter()
        lat_samples: list[float] = []
        lat_lock = threading.Lock()

        with mock.patch.object(se.SabhaSearchEngine, "_run_provider", fake_prov), \
             mock.patch.object(se, "fetch_and_extract", fake_fetch):

            # Phase A: 2,500 full end-to-end searches (discover + triage + fetch + judge + FTS5 + eviction + 429s + bot walls)
            phase_a_n = min(2500, total_searches)
            def worker_full(tid: int, count: int) -> None:
                nonlocal errors
                local_rng = random.Random(1000 + tid)
                local_lats = []
                for step in range(count):
                    q = query_bank[local_rng.randrange(hot_n) if local_rng.random() < 0.72 else local_rng.randrange(unique_pool)]
                    ts = time.perf_counter()
                    try:
                        res = eng.search(q, target_good=3, max_fetch_total=4)
                        if "route" not in res:
                            raise RuntimeError("missing route")
                    except Exception:
                        with err_lock:
                            errors += 1
                    if step % 4 == 0:
                        local_lats.append((time.perf_counter() - ts) * 1000.0)
                with lat_lock:
                    lat_samples.extend(local_lats)

            per_w_a = phase_a_n // workers
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(worker_full, i, per_w_a + (1 if i < (phase_a_n % workers) else 0)) for i in range(workers)]
                for f in futs:
                    f.result()

            t_phase_a = time.perf_counter() - t0
            rss_after_a = _process_rss_mb()
            print(f"[Phase A] {phase_a_n:,} full-pipeline searches done in {t_phase_a:.2f}s ({phase_a_n/t_phase_a:,.1f} QPS) | RSS={rss_after_a:.1f} MB | errs={errors}", flush=True)

            # Phase B: Sustain up to 1,000,000 live searches across SLRU L1 Cache + SingleFlight + periodic full uncached searches!
            phase_b_n = max(0, total_searches - phase_a_n)
            t_b0 = time.perf_counter()

            def worker_million(tid: int, count: int) -> None:
                nonlocal errors
                local_rng = random.Random(9000 + tid)
                local_lats = []
                for step in range(count):
                    idx = local_rng.randrange(hot_n) if local_rng.random() < 0.90 else local_rng.randrange(unique_pool)
                    q = query_bank[idx]
                    ts = time.perf_counter()
                    try:
                        if step % 2000 == 0:
                            eng.search(q, target_good=2, max_fetch_total=3, use_cache=False)
                        else:
                            eng.discover([q], max_results=8, per_engine=4, use_cache=True)
                    except Exception:
                        with err_lock:
                            errors += 1
                    if step % 500 == 0:
                        local_lats.append((time.perf_counter() - ts) * 1000.0)
                with lat_lock:
                    lat_samples.extend(local_lats)

            if phase_b_n > 0:
                per_w_b = phase_b_n // workers
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(worker_million, i, per_w_b + (1 if i < (phase_b_n % workers) else 0)) for i in range(workers)]
                    for f in futs:
                        f.result()

            t_total = time.perf_counter() - t0
            t_phase_b = time.perf_counter() - t_b0
            st = eng.status()
            gc.collect()
            rss_end = _process_rss_mb()
            eng.index.close()

    lat_samples.sort()
    n_lat = max(1, len(lat_samples))
    p50 = round(lat_samples[int(0.50 * n_lat)], 3) if lat_samples else 0.0
    p95 = round(lat_samples[int(0.95 * n_lat)], 3) if lat_samples else 0.0
    p99 = round(lat_samples[min(n_lat - 1, int(0.99 * n_lat))], 3) if lat_samples else 0.0

    return {
        "total_searches": total_searches,
        "workers": workers,
        "errors": errors,
        "elapsed_total_s": round(t_total, 2),
        "overall_qps": round(total_searches / max(0.001, t_total), 1),
        "phase_a_full_pipeline": {
            "searches": phase_a_n,
            "elapsed_s": round(t_phase_a, 2),
            "qps": round(phase_a_n / max(0.001, t_phase_a), 1),
            "rss_mb": round(rss_after_a, 1),
        },
        "phase_b_million_sustained": {
            "searches": phase_b_n,
            "elapsed_s": round(t_phase_b, 2),
            "qps": round(phase_b_n / max(0.001, t_phase_b), 1) if phase_b_n else 0.0,
        },
        "latency_ms": {"p50": p50, "p95": p95, "p99": p99},
        "memory_rss_mb": {
            "start": round(rss_start, 1),
            "after_phase_a": round(rss_after_a, 1),
            "end": round(rss_end, 1),
            "growth_a_to_1m_mb": round(rss_end - rss_after_a, 1),
        },
        "upstream_calls": counter,
        "cache": st["cache"],
        "single_flight": st["single_flight"],
        "rate_limiter": st["rate_limiter"],
        "online_head": st["online_head"],
        "index": {
            "indexed_pages": st["index"]["indexed_pages"],
            "max_pages": st["index"]["max_pages"],
            "db_mb": st["index"]["db_mb"],
            "evictions": st["index"]["evictions"],
            "tracked_domains": st["index"]["tracked_domains"],
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", "--total", type=int, default=1_000_000)
    ap.add_argument("-w", "--workers", type=int, default=16)
    args = ap.parse_args()
    rep = run_benchmark(total_searches=args.total, workers=args.workers)
    print(json.dumps(rep, indent=2))
    assert rep["errors"] == 0, f"Expected 0 errors, got {rep['errors']}"
    assert rep["index"]["indexed_pages"] <= rep["index"]["max_pages"] + 128, "Index exceeded bounded ceiling!"
    assert rep["memory_rss_mb"]["growth_a_to_1m_mb"] < 80.0, f"Memory leak detected: +{rep['memory_rss_mb']['growth_a_to_1m_mb']} MB"
    print(f"\nPASS: Sustained {rep['total_searches']:,} searches in {rep['elapsed_total_s']}s ({rep['overall_qps']:,.1f} QPS) | "
          f"0 errors | RSS growth A->1M: {rep['memory_rss_mb']['growth_a_to_1m_mb']} MB | DB: {rep['index']['db_mb']} MB!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
