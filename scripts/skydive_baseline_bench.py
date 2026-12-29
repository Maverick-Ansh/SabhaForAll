"""On baseline 40576b0, measure full non-streaming ModelClient requests and validation."""

import asyncio
import time
import json
from pathlib import Path
from sabha.skydive.brain import ModelClient
from sabha.skydive import actions as A, prompt as P
from scripts.skydive_fast_bench import TASKS, correct


async def run():
    model = ModelClient(think="off", temperature=0)
    for i in range(-1, 4):
        obs = json.loads(Path(f"bench/box/form-{5 - i}.json").read_text())
        task, kinds, value = TASKS[i % len(TASKS)]
        start = time.perf_counter()
        messages = P.trim(
            [dict(role="system", content=P.SYSTEM_PROMPT), P.task_message(task), P.observation_message(obs)]
        )
        reply = await model.chat(messages, A.TOOLS)
        f = reply.tool_calls[0]
        action = A.parse_call(f["name"], f["arguments"], A.Shot(1280, 800, frozenset({1, 2, 3, 4}))).action
        ms = round(1000 * (time.perf_counter() - start), 3)
        print(
            json.dumps(
                dict(
                    trial=i,
                    ms=ms,
                    usage=reply.usage,
                    action=action,
                    correct=correct(action, kinds[0], value, obs),
                )
            ),
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(run())
