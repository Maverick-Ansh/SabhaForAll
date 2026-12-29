"""Build a long line-format replay locally, then run the fixture against the selected server."""

import argparse
import json
from pathlib import Path
import time
import urllib.request

from sabha.skydive import prompt as P


def build():
    base = Path("bench/box")
    messages = [
        {"role": "system", "content": P.system_prompt("lines", 6)},
        P.task_message("After the count reaches seven, type 'ready' in Order note. Do not submit."),
    ]
    for i in range(20):
        count = max(0, i - 12)
        obs = json.loads((base / f"form-{count}.json").read_text())
        messages.append(P.observation_message(obs))
        if i == 19:
            break
        line = "wait 0.25" if i < 12 else "click #1"
        result = "done: waited" if i < 12 else f"done: Count up now reads {count + 1}"
        messages.extend(
            [{"role": "assistant", "content": line, "_lines": [line]}, P.lines_results([(line, result)])]
        )
    for mode in ("exact", "default"):
        trimmed = P.trim(messages, keep_turns=10, keep_images=3, hysteresis=mode == "default")
        (base / f"history-{mode}.json").write_text(json.dumps(trimmed), encoding="utf-8")


def run():
    for mode in ("exact", "default"):
        messages = json.loads(Path(f"bench/box/history-{mode}.json").read_text(encoding="utf-8"))
        images = sum(
            1
            for m in messages
            if isinstance(m["content"], list)
            for part in m["content"]
            if part["type"] == "image_url"
        )
        for trial in range(2):
            body = dict(
                messages=messages,
                model="holo4",
                temperature=0,
                max_tokens=80,
                stream=False,
                chat_template_kwargs={"enable_thinking": False},
                cache_prompt=bool(trial),
            )
            req = urllib.request.Request(
                "http://127.0.0.1:8090/v1/chat/completions",
                json.dumps(body).encode(),
                {"Content-Type": "application/json"},
            )
            start = time.perf_counter()
            with urllib.request.urlopen(req, timeout=90) as response:
                result = json.load(response)
            print(
                json.dumps(
                    dict(
                        mode=mode,
                        images=images,
                        trial=trial,
                        usage=result["usage"],
                        ms=round((time.perf_counter() - start) * 1000, 2),
                        timings=result["timings"],
                        content=result["choices"][0]["message"]["content"],
                    )
                ),
                flush=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true")
    if parser.parse_args().build:
        build()
    else:
        run()
