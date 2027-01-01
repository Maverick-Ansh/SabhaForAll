"""Read-only manager replay using production inference and an inert test transport."""

import asyncio
import json
import runpy
from pathlib import Path

from sabha.skydive import brain

QUESTIONS = [
    "What is the existing text in the Prefilled field? Do not change anything.",
    "Which color is currently selected? Do not change anything.",
    "How many times has Primary Action been clicked? Just tell me the number.",
]


async def main():
    fake = runpy.run_path("tests/test_skydive_brain.py")["FakeHands"]
    obs = json.loads(Path("bench/box/complex.json").read_text())
    model = brain.ModelClient(think="off", temperature=0)
    mgr = brain.SkydiveManager(lambda *args: None, model=model)
    mgr.wire = "lines"
    mgr.clocks_log = ""
    try:
        for q in QUESTIONS:
            hands = fake(obs=obs)
            mgr.set_hands(hands)
            task = mgr.submit(q)
            async with asyncio.timeout(30):
                while task.state not in {"done", "failed", "stopped"}:
                    await asyncio.sleep(0.01)
            print(
                json.dumps(
                    dict(
                        question=q,
                        answer=task.answer,
                        state=task.state,
                        steps=task.steps,
                        actions=hands.acts,
                        observations=hands.observes,
                    )
                ),
                flush=True,
            )
    finally:
        await mgr.close()


if __name__ == "__main__":
    asyncio.run(main())
