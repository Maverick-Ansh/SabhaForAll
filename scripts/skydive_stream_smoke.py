"""Exercise the deployed client and line parser with a recorded observation, without running hands."""

import asyncio
import json
import time
from pathlib import Path

from sabha.skydive import actions as A, prompt as P
from sabha.skydive.brain import ModelClient
from scripts.skydive_fast_bench import TASKS, correct

GUIDE = """Always use the command language, even when no click is needed.
For a question that you can answer from the current observation, emit only: answer "your answer"
Never explain outside a command. Stop immediately after opening another page or tab.
Use hover for hover requests. When replacing a field, use clear. Use select directly on a dropdown."""


async def measure(model, obs, task, extra=""):
    system = P.system_prompt("lines", 6) + ("\n" + extra if extra else "")
    messages = P.trim(
        [{"role": "system", "content": system}, P.task_message(task), P.observation_message(obs)]
    )
    index = A.element_index(obs)
    shot = A.Shot(obs["viewport"]["w"], obs["viewport"]["h"], frozenset(index))
    parser = A.LineParser(shot, index)
    start = time.perf_counter()
    row = {"task": task, "events": [], "extra": bool(extra)}

    def clock():
        return round((time.perf_counter() - start) * 1000, 3)

    def record(lines):
        for line in lines:
            valid = line.parsed and line.parsed.kind in ("act", "answer", "ask")
            if valid:
                row.setdefault("first_command_ms", clock())
            row["events"].append(
                {
                    "line": line.raw,
                    "kind": line.parsed.kind if line.parsed else "prose",
                    "action": line.parsed.action if valid else None,
                    "ms": clock(),
                }
            )

    async for event in model.stream(messages, None):
        if event.kind in ("content", "reasoning"):
            row.setdefault("ttft_ms", clock())
        if event.kind == "content":
            record(parser.feed(event.text))
        if event.kind == "end":
            if event.finish == "stop":
                record(parser.flush())
            row.update(finish=event.finish, usage=event.usage, timings=event.timings)
    row["full_ms"] = clock()
    return row


async def run():
    model = ModelClient(think="off", temperature=0)
    try:
        for i in range(-1, 4):
            obs = json.loads(Path(f"bench/box/form-{i + 1}.json").read_text())
            task, kinds, value = TASKS[i % 4]
            row = await measure(model, obs, task)
            row["both"] = len(row["events"]) == 2 and all(
                correct(item["action"], kind, value, obs) for item, kind in zip(row["events"], kinds)
            )
            print(json.dumps(dict(row, trial=i)), flush=True)
        obs = json.loads(Path("bench/box/complex.json").read_text())
        tasks = [
            "What is the existing text in the Prefilled field? Do not change anything.",
            "Click Open Second Tab and then report the page title after it loads.",
            "Select Blue, type 'sky' in Greeting, and click Stable Button once.",
            "Which color is currently selected? Do not change anything.",
            "How many times has Primary Action been clicked? Just tell me the number.",
        ]
        for extra in ("", GUIDE):
            for task in tasks:
                print(json.dumps(await measure(model, obs, task, extra)), flush=True)
    finally:
        await model.aclose()


if __name__ == "__main__":
    asyncio.run(run())
