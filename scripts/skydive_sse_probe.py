"""Time client cancellation and tool deltas on an otherwise idle, single-slot llama-server."""

import json
import time
import urllib.request

from sabha.skydive.actions import TOOLS

URL = "http://127.0.0.1:8090"


def stream(text, **extra):
    body = dict(
        model="holo4",
        messages=[{"role": "user", "content": text}],
        temperature=0,
        max_tokens=256,
        stream=True,
        chat_template_kwargs={"enable_thinking": False},
        **extra,
    )
    req = urllib.request.Request(
        URL + "/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    return urllib.request.urlopen(req, timeout=90)


def slot():
    with urllib.request.urlopen(URL + "/slots", timeout=5) as response:
        return json.load(response)[0]["is_processing"]


def events(response):
    for line in response:
        if line.startswith(b"data:"):
            if line[5:].strip() == b"[DONE]":
                return
            for choice in json.loads(line[5:]).get("choices", []):
                yield choice


def cancel():
    with stream("Count from one to two hundred in words, separated by commas.") as response:
        pieces = 0
        for event in events(response):
            if event["delta"].get("content"):
                pieces += 1
            if pieces == 4:
                assert slot(), "generation already finished"
                start = time.perf_counter()
                response.close()
                polls = 1
                while slot():
                    if time.perf_counter() - start > 10:
                        raise TimeoutError("slot still busy")
                    polls += 1
                    time.sleep(0.002)
                return {"idle_ms": round((time.perf_counter() - start) * 1000, 3), "polls": polls}
    raise RuntimeError("no output to cancel")


def parallel():
    times = {}
    start = time.perf_counter()

    def elapsed():
        return round((time.perf_counter() - start) * 1000, 3)

    text = (
        "Call the new_tab tool exactly twice in this response. The first URL is https://example.org/alpha "
        "and the second URL is https://example.com/beta. Output both tool calls, no other text."
    )
    tools = [t for t in TOOLS if t["function"]["name"] == "new_tab"]
    with stream(text, tools=tools, tool_choice="required", parallel_tool_calls=True) as response:
        for event in events(response):
            for delta in event["delta"].get("tool_calls", []):
                call = times.setdefault(delta["index"], {"first_ms": elapsed(), "fragments": 0, "args": ""})
                call["fragments"] += 1
                call["last_ms"] = elapsed()
                call["args"] += delta.get("function", {}).get("arguments") or ""
                if "valid_ms" not in call:
                    try:
                        if "url" in json.loads(call["args"]):
                            call["valid_ms"] = elapsed()
                    except ValueError:
                        pass
    return {"calls": times, "done_ms": elapsed()}


if __name__ == "__main__":
    assert not slot(), "wait for the planner benchmark to finish"
    for probe, repeats in ((cancel, 8), (parallel, 3)):
        for i in range(repeats):
            print(json.dumps(dict(trial=i, probe=probe.__name__, **probe())), flush=True)
