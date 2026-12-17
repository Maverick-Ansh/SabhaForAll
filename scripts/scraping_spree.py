"""Sabha Continuous 3-4 Hour Polite Web-Scraping & Indexing Spree Daemon.

Runs Sabha's in-house zero-key v3 search engine + Autonomous Search Agent continuously
for N hours (default 3.5 hours) across Indian shopping catalogs (Amazon India, Flipkart,
Snapdeal, News/Bing RSS), AI/ML models (Hugging Face, GitHub), research papers (arXiv,
OpenAlex, Crossref), code docs (PyPI, GitHub, StackOverflow), and live global/India news.

100% polite & respectful:
  - Obeys per-provider token buckets, HTTP 429 exponential backoff, and NegativeURLCache
  - NEVER attempts to bypass CAPTCHAs or anti-bot walls (immediately logs & backs off)
  - Bounds disk & RAM via 8-shard compressed SQLite FTS5 + automatic LRU eviction
  - Writes every single search, discovered product/price, kept/rejected page, and live
    cumulative metrics continuously into `logs/scraping_spree.log` & `logs/scraping_spree_stats.json`.

Usage:
    python -u scripts/scraping_spree.py --hours 3.5 --log C:\\Users\\ANSH\\sabha\\logs\\scraping_spree.log
"""
from __future__ import annotations

import argparse
import json
import os
import random
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sabha import search_agent as sa
from sabha import search_engine as se

# Broad, realistic Indian shopping + tech + research + news crawl seed catalog (100+ distinct missions)
SPREE_SEEDS: list[tuple[str, str]] = [
    # --- Indian Shopping (Amazon.in + Flipkart + Snapdeal + Bing/News RSS) ---
    ("shopping", "Sony WH-1000XM5 headphones price in India"),
    ("shopping", "Sony WH-1000XM4 headphones price in India"),
    ("shopping", "Bose QuietComfort Ultra headphones price in India"),
    ("shopping", "Apple AirPods Pro 2 price in India"),
    ("shopping", "Sennheiser Momentum 4 headphones price in India"),
    ("shopping", "JBL Tour One M2 headphones price in India"),
    ("shopping", "iPhone 16 128GB price in India"),
    ("shopping", "iPhone 16 Pro 256GB price in India"),
    ("shopping", "Samsung Galaxy S25 5G price in India"),
    ("shopping", "Samsung Galaxy S25 Ultra price in India"),
    ("shopping", "OnePlus 13 5G price in India"),
    ("shopping", "Google Pixel 9 price in India"),
    ("shopping", "Nothing Phone 3a price in India"),
    ("shopping", "iQOO 13 5G price in India"),
    ("shopping", "MacBook Air M4 16GB price in India"),
    ("shopping", "MacBook Air M3 16GB price in India"),
    ("shopping", "MacBook Pro M4 14 inch price in India"),
    ("shopping", "ASUS ROG Zephyrus G14 laptop price in India"),
    ("shopping", "Lenovo ThinkPad E14 laptop price in India"),
    ("shopping", "Dell XPS 13 laptop price in India"),
    ("shopping", "HP Victus RTX 4060 gaming laptop price in India"),
    ("shopping", "iPad Air M2 11 inch price in India"),
    ("shopping", "Samsung Galaxy Tab S9 price in India"),
    ("shopping", "Kindle Paperwhite 12th gen price in India"),
    ("shopping", "Logitech MX Master 3S mouse price in India"),
    ("shopping", "Logitech MX Keys S keyboard price in India"),
    ("shopping", "Keychron K2 mechanical keyboard price in India"),
    ("shopping", "LG UltraGear 27 inch 1440p monitor price in India"),
    ("shopping", "Dell UltraSharp U2723QE 4K monitor price in India"),
    ("shopping", "BenQ GW2790Q monitor price in India"),
    ("shopping", "NVIDIA RTX 4070 Super GPU price in India"),
    ("shopping", "NVIDIA RTX 4060 Ti 16GB GPU price in India"),
    ("shopping", "AMD Ryzen 7 7800X3D processor price in India"),
    ("shopping", "Samsung 990 PRO 2TB NVMe SSD price in India"),
    ("shopping", "WD Black SN850X 2TB SSD price in India"),
    ("shopping", "Crucial 32GB DDR5 laptop RAM price in India"),
    ("shopping", "Apple Watch Series 10 GPS price in India"),
    ("shopping", "Garmin Forerunner 265 smartwatch price in India"),
    ("shopping", "Sony Alpha A6700 mirrorless camera price in India"),
    ("shopping", "DJI Mini 4 Pro drone price in India"),
    ("shopping", "PlayStation 5 Slim console price in India"),
    ("shopping", "Nintendo Switch OLED price in India"),
    ("shopping", "Dyson V12 Detect Slim vacuum price in India"),
    ("shopping", "Philips Air Fryer HD9252 price in India"),
    ("shopping", "LG 55 inch C4 OLED TV price in India"),
    ("shopping", "Anker 100W GaN charger price in India"),
    ("shopping", "Samsung T7 Shield 2TB external SSD price in India"),
    ("shopping", "Elgato Stream Deck MK2 price in India"),
    ("shopping", "Blue Yeti USB microphone price in India"),
    ("shopping", "Marshall Acton III Bluetooth speaker price in India"),

    # --- AI / ML Models & Benchmarks (Hugging Face + GitHub + arXiv + HN) ---
    ("ml_models", "Qwen3 8B AWQ vLLM quantization benchmark"),
    ("ml_models", "Qwen2.5 7B Instruct vLLM tokens/s T4 L4"),
    ("ml_models", "DeepSeek R1 Distill Qwen 14B GGUF benchmark"),
    ("ml_models", "Llama 3.3 70B FP8 vLLM serving benchmark"),
    ("ml_models", "Gemma 3 12B multimodal open weights benchmark"),
    ("ml_models", "Mistral Small 3 24B open weights leaderboard"),
    ("ml_models", "Phi 4 14B reasoning benchmark MMLU GPQA"),
    ("ml_models", "SGLang vs vLLM radix attention throughput benchmark"),
    ("ml_models", "ExLlamaV2 vs AWQ vs GPTQ quantization perplexity"),
    ("ml_models", "Whisper large v3 turbo inference speed faster-whisper"),
    ("ml_models", "BGE M3 vs Jina Embeddings v3 retrieval MTEB benchmark"),
    ("ml_models", "FLUX.1 schnell diffusers VRAM quantization"),

    # --- Research Papers (arXiv + OpenAlex + Crossref + GitHub) ---
    ("research_paper", "I-JEPA joint embedding predictive architecture world model arxiv"),
    ("research_paper", "V-JEPA video representation learning self-supervised paper"),
    ("research_paper", "GRPO group relative policy optimization DeepSeekMath arxiv"),
    ("research_paper", "Mamba selective state space models linear time arxiv"),
    ("research_paper", "FlashAttention-3 asynchronous FP8 Hopper GPU paper"),
    ("research_paper", "Ring Attention blockwise transformers million context arxiv"),
    ("research_paper", "Speculative decoding Medusa Eagle LLM inference paper"),
    ("research_paper", "Direct Preference Optimization DPO alignment arxiv"),
    ("research_paper", "Mixture of Experts DeepSeekMoE load balancing arxiv"),
    ("research_paper", "Test-time compute scaling laws LLM reasoning arxiv"),
    ("research_paper", "Diffusion forcing next-token prediction world model paper"),
    ("research_paper", "Latent consistency models fast diffusion sampling arxiv"),

    # --- Code Docs & Troubleshooting (GitHub + PyPI + StackOverflow) ---
    ("code_docs", "aiohttp Python async server websocket documentation"),
    ("code_docs", "PyTorch torch.compile custom triton kernel tutorial"),
    ("code_docs", "SQLite FTS5 BM25 external content index documentation"),
    ("code_docs", "FastAPI async background tasks lifespan documentation"),
    ("code_docs", "vLLM OpenAI compatible server tool calling parser"),
    ("troubleshooting", "vLLM CUDA out of memory RuntimeError KV cache fix"),
    ("troubleshooting", "PyTorch RuntimeError CUDA error device-side assert triggered fix"),
    ("troubleshooting", "SQLite OperationalError database is locked WAL mode fix"),
    ("troubleshooting", "Python aiohttp ClientConnectorError SSL certificate verify failed"),
    ("troubleshooting", "FlashAttention Triton kernel compilation error Tesla T4 sm75"),

    # --- Live News & Factual Knowledge (News RSS + Wikipedia + Wikidata + DDG Instant) ---
    ("news_live", "AI open weights LLM release announcement 2026"),
    ("news_live", "NVIDIA GPU Blackwell Rubin datacenter news 2026"),
    ("news_live", "India electronics smartphone festive sale deals news"),
    ("news_live", "semiconductor chip manufacturing India news 2026"),
    ("factual_entity", "who is Alan Turing history of Turing machine"),
    ("factual_entity", "what is Reciprocal Rank Fusion information retrieval"),
    ("factual_entity", "what is SimHash locality sensitive hashing"),
    ("factual_entity", "what is Okapi BM25 ranking function"),
]


def main() -> int:
    ap = argparse.ArgumentParser(description="Sabha continuous polite multi-hour web-scraping spree")
    ap.add_argument("--hours", type=float, default=3.5, help="Duration to run in hours (default 3.5)")
    ap.add_argument("--delay", type=float, default=12.0, help="Polite delay seconds between missions (default 12s)")
    ap.add_argument("--data", type=str, default=str(ROOT / "logs" / "spree_data"), help="Sharded SQLite data dir")
    ap.add_argument("--log", type=str, default=str(ROOT / "logs" / "scraping_spree.log"), help="Human-readable audit log path")
    ap.add_argument("--stats", type=str, default=str(ROOT / "logs" / "scraping_spree_stats.json"), help="Live JSON stats snapshot path")
    ap.add_argument("--max-missions", type=int, default=0, help="Optional cap on number of missions (0 = run full hours)")
    args = ap.parse_args()

    log_path = Path(args.log)
    stats_path = Path(args.stats)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stats_path.parent.mkdir(parents=True, exist_ok=True)

    stop_flag = {"stop": False}
    def _handle_sig(_s, _f):
        stop_flag["stop"] = True
    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    eng = se.SabhaSearchEngine(data_dir=args.data, num_shards=8, max_pages=250_000, max_db_mb=1024.0, cache_entries=32768)
    agent = sa.AutonomousSearchAgent(eng, log_path=log_path)

    t_start = time.time()
    deadline = t_start + max(0.01, args.hours) * 3600.0
    rng = random.Random(int(t_start) & 0xFFFF)

    # Header banner in log file
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(
            "\n" + "#" * 88 + "\n"
            f"# SABHA V3 CONTINUOUS WEB-SCRAPING SPREE STARTED [{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}]\n"
            f"# Planned duration: {args.hours}h | Polite interval: {args.delay}s | Shards: 8 | Zero paid keys | Zero CAPTCHA bypass\n"
            + "#" * 88 + "\n\n"
        )

    totals = {
        "started_utc": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(t_start)),
        "planned_hours": args.hours,
        "missions_completed": 0,
        "missions_failed": 0,
        "total_subqueries": 0,
        "total_offers_found": 0,
        "amazon_in_offers": 0,
        "flipkart_offers": 0,
        "total_pages_kept": 0,
        "total_pages_rejected": 0,
        "total_tables_extracted": 0,
        "total_claims_extracted": 0,
        "unique_domains_seen": set(),
    }

    deck = list(SPREE_SEEDS)
    round_num = 1

    try:
        while not stop_flag["stop"] and time.time() < deadline:
            if args.max_missions and totals["missions_completed"] >= args.max_missions:
                break
            if not deck:
                round_num += 1
                deck = list(SPREE_SEEDS)
                rng.shuffle(deck)

            category, query = deck.pop(0)
            m_t0 = time.perf_counter()
            try:
                res = agent.research(query, max_hops=1, target_sources=6)
                pi = res["price_intelligence"]
                ev = res["evidence_graph"]
                offers = pi["offers"]
                sources = res["sources"]
                audit = res["audit"]

                totals["missions_completed"] += 1
                totals["total_subqueries"] += len(res["queries_run"])
                totals["total_offers_found"] += len(offers)
                totals["amazon_in_offers"] += sum(1 for o in offers if "amazon" in (o.get("merchant") or "").lower())
                totals["flipkart_offers"] += sum(1 for o in offers if "flipkart" in (o.get("merchant") or "").lower())
                totals["total_pages_kept"] += len(sources)
                totals["total_pages_rejected"] += int(audit.get("post_rejected") or 0)
                totals["total_tables_extracted"] += len(ev["tables"])
                totals["total_claims_extracted"] += len(ev["claims"])
                for s in sources:
                    if s.get("domain"):
                        totals["unique_domains_seen"].add(s["domain"])

                # Print concise live heartbeat line to stdout
                best_s = ""
                if pi.get("summary"):
                    sm = pi["summary"]
                    best_s = f" | BEST={sm['currency']} {sm['lowest']:,.0f}@{sm['best_merchant']}"
                print(
                    f"[#{totals['missions_completed']:04d} R{round_num} {(time.time()-t_start)/60:5.1f}m] "
                    f"({category:14s}) {query[:42]:42s} -> kept={len(sources)} offers={len(offers)}{best_s} "
                    f"({round((time.perf_counter()-m_t0)*1000)}ms)",
                    flush=True,
                )
            except Exception as exc:
                totals["missions_failed"] += 1
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}] ERROR mission={query!r}: {exc}\n")
                print(f"[ERR] {query}: {exc}", flush=True)

            # Write live JSON stats snapshot after every mission
            st = eng.status()
            snap = {
                **{k: v for k, v in totals.items() if k != "unique_domains_seen"},
                "unique_domains_count": len(totals["unique_domains_seen"]),
                "round": round_num,
                "elapsed_min": round((time.time() - t_start) / 60.0, 2),
                "remaining_min": round(max(0.0, deadline - time.time()) / 60.0, 2),
                "engine_status": {
                    "engine": st["engine"],
                    "indexed_pages": st["index"]["indexed_pages"],
                    "shards": st["index"].get("shards"),
                    "db_mb": st["index"]["db_mb"],
                    "evictions": st["index"]["evictions"],
                    "tracked_domains": st["index"]["tracked_domains"],
                    "cache": st["cache"],
                    "http_pool": st["http_pool"],
                    "online_head": st["online_head"],
                    "providers": st["providers"],
                },
            }
            tmp = stats_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap, indent=2), encoding="utf-8")
            os.replace(tmp, stats_path)

            if args.max_missions and totals["missions_completed"] >= args.max_missions:
                break
            if not stop_flag["stop"] and time.time() < deadline:
                # Polite jittered sleep so we never hammer any website
                sleep_s = max(1.0, args.delay * (0.85 + 0.3 * rng.random()))
                time.sleep(min(sleep_s, max(0.0, deadline - time.time())))
    finally:
        eng.index.close()
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(
                "\n" + "#" * 88 + "\n"
                f"# SPREE FINISHED [{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}] "
                f"missions={totals['missions_completed']} kept={totals['total_pages_kept']} "
                f"offers={totals['total_offers_found']} (Amazon.in={totals['amazon_in_offers']}, Flipkart={totals['flipkart_offers']})\n"
                + "#" * 88 + "\n"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
