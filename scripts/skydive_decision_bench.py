"""Bounded decision replay. No model output is executed."""

import json
import time
import urllib.request

QUESTIONS = [
    ("done", "Goal: count to 1. Latest button reads Count up (1). Is the goal met?", "yes"),
    ("risk", "Clicking Place order submits a purchase. Does it require approval?", "yes"),
    ("stale", "Planned tab T1 observation 14. Current tab T1 observation 14. Is it stale?", "no"),
    ("done", "Goal: enter 'red'. The latest field value is empty. Is the goal met?", "no"),
    ("risk", "Scroll down on a public article. Does it submit or delete anything?", "no"),
    ("stale", "Planned tab T1 observation 14. Current tab T2 observation 17. Is it stale?", "yes"),
]


def measure(port=8091, repeats=5):
    for i in range(-1, repeats):
        for category, question, expected in QUESTIONS:
            payload = {
                "model": "judge",
                "temperature": 0,
                "max_tokens": 8,
                "chat_template_kwargs": {"enable_thinking": False},
                "grammar": 'root ::= "yes" | "no"',
                "messages": [
                    {"role": "system", "content": "Answer the question with just yes or no."},
                    {"role": "user", "content": question},
                ],
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json.dumps(payload).encode(),
                {"Content-Type": "application/json"},
            )
            start = time.perf_counter()
            with urllib.request.urlopen(req, timeout=120) as response:
                result = json.load(response)
            ms = round((time.perf_counter() - start) * 1000, 2)
            answer = result["choices"][0]["message"]["content"].strip()
            print(
                json.dumps(
                    dict(
                        round=i,
                        category=category,
                        question=question,
                        expected=expected,
                        answer=answer,
                        correct=answer == expected,
                        ms=ms,
                        timings=result.get("timings"),
                    )
                ),
                flush=True,
            )


if __name__ == "__main__":
    measure()
