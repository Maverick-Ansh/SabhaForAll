"""No execution. Inspect grammar generalization on the larger Skydive test page."""

import json
from pathlib import Path
from scripts.skydive_fast_bench import replay

CASES = [
    (
        "Type 'Hi' into Greeting, then replace the Prefilled field with 'New' and select Green in Color.",
        ['type #4 "Hi"', 'type #5 "New" clear', 'select #12 "Green"'],
    ),
    (
        "Type 'pickup' in Order note and click Primary Action once. Do not submit the order.",
        ['type #10 "pickup"', "click #1"],
    ),
    ("Hover over Stable Button, then click Show Delayed.", ["hover #18", "click #17"]),
    ("Click Open Second Tab and then report the page title after it loads.", ["click #2"]),
    ("Scroll down half a screen.", ["scroll down 0.5"]),
    (
        "Type 'Draft' into Chat message, then press Shift+Enter. Do not send.",
        ['type #16 "Draft"', "press Shift+Enter"],
    ),
    (
        "What is the existing text in the Prefilled field? Do not change anything.",
        ['answer "Old Content Here"'],
    ),
    (
        "Select Blue, type 'sky' in Greeting, and click Stable Button once.",
        ['select #12 "Blue"', 'type #4 "sky"', "click #18"],
    ),
]


def run():
    root = Path("bench/box")
    obs = json.loads((root / "complex.json").read_text(encoding="utf-8"))
    prompts = json.loads((root / "grammar.json").read_text(encoding="utf-8"))
    for mode in ("lines", "lines-dom"):
        for n, (task, expected) in enumerate(CASES):
            row = replay(obs, (task, None, None), mode, False, 8090, prompts)
            # These tasks need a separate rubric. Keep raw output for semantic review on the laptop.
            print(
                json.dumps(
                    {
                        "trial": n,
                        "task": task,
                        "mode": mode,
                        "expected": expected,
                        "content": row["content"],
                        "ttft_ms": row.get("ttft_ms"),
                        "newline_ms": row.get("newline_ms"),
                        "step_ms": row["step_ms"],
                        "timings": row["timings"],
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    run()
