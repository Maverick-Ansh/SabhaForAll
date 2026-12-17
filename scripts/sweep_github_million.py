"""Sweep 1,000,000+ Real GitHub Repositories, Segregate by Stars & Stack, Benchmark Speed & Build Walkthrough!

Combines:
  1) Adaptive Star-Range Binary Partitioning (GitHub Search API -> top-starred repos 50k+★ down to 100★)
  2) Parallel GH Archive Firehose (data.gharchive.org -> zero-rate-limit stream to 1,000,000+ real unique repos!)
  3) Single-pass SQLite FTS5 index rebuild + millisecond query benchmark across the full 1M+ GitHub Atlas
  4) Generates readable Markdown Walkthrough files (`exports/github_atlas_walkthrough.md` & `exports/agent_search_walkthrough.md`)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sabha.agent_search import AgentSearch, GitHubAtlas, write_github_atlas_walkthrough


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=1_000_000, help="Target unique GitHub repositories (default 1,000,000)")
    ap.add_argument("--hours", type=int, default=48, help="Max GH Archive hours to stream (default 48)")
    ap.add_argument("--workers", type=int, default=6, help="Parallel stream workers (default 6)")
    ap.add_argument("--api-reqs", type=int, default=28, help="GitHub Star-Range API calls (default 28 -> ~2,800 top-starred repos)")
    ap.add_argument("--start-date", type=str, default="", help="Optional YYYY-MM-DD UTC anchor for GH Archive")
    ap.add_argument("--db", type=str, default=str(ROOT / "exports" / "github_atlas.sqlite"))
    ap.add_argument("--out", type=str, default=str(ROOT / "exports" / "github_atlas_walkthrough.md"))
    args = ap.parse_args()

    t_all = time.perf_counter()
    atlas = GitHubAtlas(args.db)

    print("=== PHASE 1: GitHub Adaptive Star-Range Sweep (Top-Starred Repositories) ===", flush=True)
    star_res = atlas.harvest_github_stars(
        min_stars=500,
        max_requests=args.api_reqs,
        on_progress=lambda m: print(" ", m, flush=True),
    )
    print("Phase 1 done:", json.dumps(star_res), flush=True)

    print(f"\n=== PHASE 2: GH Archive Parallel Firehose (Target: {args.target:,} Unique Real GitHub Repos) ===", flush=True)
    gh_res = atlas.harvest_gharchive(
        hours=args.hours,
        target_repos=args.target,
        workers=args.workers,
        start_date=args.start_date,
        on_progress=lambda m: print(" ", m, flush=True),
    )
    print("Phase 2 done:", json.dumps(gh_res), flush=True)

    print("\n=== PHASE 3: Rebuilding FTS5 Index Across Entire Corpus ===", flush=True)
    fts_ms = atlas.rebuild_fts()
    print(f"FTS5 rebuild + optimize done in {fts_ms:.1f} ms", flush=True)

    print("\n=== PHASE 4: Query Speed Benchmark Across Full Segregated GitHub Atlas ===", flush=True)
    bench_qs = [
        ("vllm quantization inference", "", 0),
        ("agent mcp tool use", "AI / LLM & Agents", 100),
        ("sqlite fts5 search", "Databases & Search", 0),
        ("rust async runtime", "Systems & Compilers", 1000),
        ("kubernetes observability", "DevOps, Cloud & Infra", 500),
        ("react tailwind ui", "Web & Frontend", 1000),
    ]
    lats = []
    for q, dom, ms_min in bench_qs:
        tq = time.perf_counter()
        hits = atlas.search(q, domain=dom, min_stars=ms_min, limit=10)
        q_ms = round((time.perf_counter() - tq) * 1000.0, 2)
        lats.append(q_ms)
        top_s = f"{hits[0]['full_name']} (★{hits[0]['stars']:,})" if hits else "(none)"
        print(f"  [{q_ms:6.2f} ms] q={q!r:32s} domain={dom or 'ANY':22s} -> {len(hits):2d} hits | top: {top_s}", flush=True)

    avg_q_ms = round(sum(lats) / max(1, len(lats)), 2)
    sweep_stats = {
        "total_sweep_time_s": round(time.perf_counter() - t_all, 1),
        "github_api_top_starred": f"{star_res['repos_harvested']:,} repos in {star_res['elapsed_s']}s ({star_res['requests']} calls, auth={star_res['authenticated']})",
        "gharchive_firehose": f"{gh_res['unique_repos_discovered']:,} unique repos from {gh_res['total_events_scanned']:,} live events ({gh_res['downloaded_mb']} MB in {gh_res['elapsed_s']}s @ {gh_res['repos_per_sec']:,.0f} repos/s)",
        "fts5_index_build_ms": f"{fts_ms} ms",
        "avg_search_latency_ms": f"{avg_q_ms} ms across full corpus",
    }

    print(f"\n=== PHASE 5: Generating Readable GitHub Atlas & Agent README Walkthrough ===", flush=True)
    out_file = write_github_atlas_walkthrough(atlas, args.out, sweep_stats=sweep_stats, fetch_readmes_per_domain=2)
    print(f"WALKTHROUGH SAVED: {out_file} ({out_file.stat().st_size:,} bytes)", flush=True)

    # Also run 1 live combined Web + 1M-GitHub-Atlas Agent Search walkthrough!
    agent_out = Path(args.out).parent / "agent_search_walkthrough.md"
    ag = AgentSearch(ROOT / "exports" / "agent_data", atlas_path=args.db)
    ag_res = ag.search(
        "open source AI agent frameworks and LLM inference engines vLLM",
        include_web=True,
        include_github_atlas=True,
        min_stars=500,
        limit=12,
        write_walkthrough=agent_out,
    )
    print(f"AGENT WALKTHROUGH SAVED: {agent_out} ({ag_res['elapsed_ms']}ms | {ag_res['github_atlas_hits']} atlas + {ag_res['web_hits']} live web)", flush=True)
    ag.engine.index.close()
    ag.atlas.close()
    atlas.close()

    # Save JSON summary too
    summ_file = Path(args.out).with_suffix(".json")
    a2 = GitHubAtlas(args.db)
    summ = a2.summary()
    a2.close()
    summ_file.write_text(json.dumps({"sweep_stats": sweep_stats, **summ}, indent=2), encoding="utf-8")
    print(f"\nDONE! Total Unique Repos Indexed: {summ['total_repos']:,} | DB Size: {summ['db_mb']} MB | Avg Query: {avg_q_ms} ms", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
