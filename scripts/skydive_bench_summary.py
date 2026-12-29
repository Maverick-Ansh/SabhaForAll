"""Read the raw JSONL files pulled from the L4. Timings are milliseconds."""

import json
import math
import statistics
import sys
from pathlib import Path


def stats(rows, field):
    nums = [row[field] for row in rows if row.get(field) is not None]
    if not nums:
        return "-"
    return round(statistics.median(nums), 2)


def summary(path):
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    print(path)
    if not rows:
        raise ValueError("The raw log has no samples")
    if "probe" in rows[0]:
        print("cancel p50 ms", stats(rows, "idle_ms"))
        for row in rows:
            if row["probe"] == "parallel":
                print(row)
        return
    if "images" in rows[0]:
        for row in rows:
            print(row["mode"], row["images"], row["usage"], row["content"], row["ms"])
        return
    if "action" in rows[0]:
        warm = [r for r in rows if r["trial"] >= 0]
        print(
            "baseline first ms",
            rows[0]["ms"],
            "warm p50 ms",
            stats(warm, "ms"),
            "correct",
            sum(r["correct"] for r in warm),
            "/",
            len(warm),
        )
        return
    if "question" in rows[0]:
        data = [r for r in rows if r["round"] >= 0]
        print(
            len(data),
            sum(r["correct"] for r in data),
            stats(data, "ms"),
            sorted(r["ms"] for r in data)[math.ceil(len(data) * 0.95) - 1],
        )
        return
    print(
        "mode  n  first-ok  both-ok  TTFT  visible  first-valid  full  p95-full  tok/s  cache  prefill-ms  prompt-tokens"
    )
    for mode in dict.fromkeys(row["mode"] for row in rows):
        for cold in (True, False):
            group = [r for r in rows if r["mode"] == mode and (r["trial"] < 0) == cold]
            data = [r for r in group if "timings" in r]
            if len(data) != len(group):
                print("missing timings", group[0].get("error"), len(group) - len(data))
            if not data:
                continue
            timings = [r["timings"] for r in data]
            print(
                mode + ("-first" if cold else "-warm"),
                len(data),
                sum(r["correct"] for r in data),
                sum(r["both"] for r in data),
                *(stats(data, k) for k in ("ttft_ms", "visible_ms", "first_ms", "step_ms")),
                round(sorted(r["step_ms"] for r in data)[math.ceil(len(data) * 0.95) - 1], 2),
                *(stats(timings, k) for k in ("predicted_per_second", "cache_n", "prompt_ms")),
                stats([r["usage"] for r in data], "prompt_tokens"),
            )


if __name__ == "__main__":
    for source in sys.argv[1:]:
        summary(source)
