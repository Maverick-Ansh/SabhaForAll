"""Paired latency benchmark: Ira's one-shot chat path vs live turns, on the same box, same prompts.

For each prompt the two paths alternate (A/B, then B/A on the next prompt) so drift in GPU load or the
tunnel hits both equally. Measured from the client, the way a browser tab experiences it:

  legacy  POST /api/ira/chat -> whole reply -> first clause -> POST /api/ira/speak -> first audio ready
  live    POST /api/ira/turns (SSE) -> first delta -> first sealed clause -> /api/ira/speak (in parallel
          with the rest of generation) -> first audio ready

"first audio ready" is when the first clip's audio is in hand (decode + output adds ~50-80 ms in the
browser for both paths). Speech cache misses are forced: every reply is fresh text.

usage: python scripts/bench_ira_latency.py --hub http://127.0.0.1:8787 [--token T] [--rounds 3] [--out f.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics as st
import time

import aiohttp

PROMPTS = [
    ("chat-short", "hey, how are you doing?"),
    ("chat-explain", "explain what a transformer's attention does, like I'm new to it"),
    ("chat-advice", "I feel stuck, can you help me think about how to start a big project?"),
    ("agent-memory", "what do you remember about my preferences?"),
    ("agent-plan", "what should I focus on next given my open loops and tasks?"),
    ("chat-long", "explain the difference between supervised, unsupervised and reinforcement learning with one example each"),
]

ABBR = {"mr", "mrs", "ms", "dr", "prof", "vs", "etc", "e.g", "i.e", "approx", "a.m", "p.m", "u.s"}


def first_clause(text: str, final: bool) -> str | None:
    """Python mirror of web/js/ira_clauses.js first-clause rule (sentence, soft break >=4 words, or 10 words)."""
    t = re.sub(r"\[[a-z]+\]", " ", text)
    for m in re.finditer(r"[.!?…](?=\s)", t + (" " if final else "")):
        before = re.search(r"([A-Za-z.]+)$", t[: m.start()])
        if before and before.group(1).lower() in ABBR:
            continue
        return t[: m.end()].strip()
    words = t.split()
    for i, w in enumerate(words[:9]):
        if w.endswith((",", ";", ":", "—")) and i + 1 >= 4 and len(words) > i + 1:
            return " ".join(words[: i + 1])
    if len(words) >= 11:
        return " ".join(words[:10])
    return t.strip() if final and t.strip() else None


def legacy_first_chunk(text: str) -> str:
    """The old client split: up to 18 words or a punctuation break after >= 8 words (ira_avatar.js clauses)."""
    words = re.sub(r"\[[a-z]+\]", " ", text).split()
    out = []
    for w in words:
        out.append(w)
        if len(out) >= 18 or (len(out) >= 8 and re.search(r"[.!?,;:…]$", w)):
            break
    return " ".join(out)


class Bench:
    def __init__(self, http: aiohttp.ClientSession, hub: str, token: str, voice: str):
        self.http, self.hub, self.voice = http, hub.rstrip("/"), voice
        self.h = {"Authorization": f"Bearer {token}"} if token else {}

    async def speak(self, text: str) -> float:
        t0 = time.perf_counter()
        async with self.http.post(f"{self.hub}/api/ira/speak", json={"text": text, "voice": self.voice, "sync": True}, headers=self.h) as r:
            body = await r.json()
            if r.status != 200 or not body.get("audio_b64"):
                raise RuntimeError(f"speak failed: {r.status}")
        return time.perf_counter() - t0

    async def legacy(self, prompt: str) -> dict:
        t0 = time.perf_counter()
        async with self.http.post(f"{self.hub}/api/ira/chat", json={"text": prompt, "source": "text"}, headers=self.h) as r:
            out = await r.json()
        t_text = time.perf_counter() - t0
        reply = (out.get("message") or {}).get("text") or ""
        chunk = legacy_first_chunk(reply)
        sp = await self.speak(chunk)
        return {"path": "legacy", "first_text": t_text, "first_audio": t_text + sp, "total": t_text,
                "chars": len(reply), "speak": sp, "tools": len(out.get("tool_trace") or [])}

    async def live(self, prompt: str) -> dict:
        t0 = time.perf_counter()
        first_text = first_audio = None
        text = ""
        speak_task = None
        lane = ""
        metrics = {}
        tools = 0
        async with self.http.post(f"{self.hub}/api/ira/turns", json={"text": prompt, "source": "text"}, headers=self.h) as r:
            buf = b""
            async for chunk in r.content.iter_any():
                buf += chunk
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    for line in frame.decode().splitlines():
                        if not line.startswith("data: "):
                            continue
                        ev = json.loads(line[6:])
                        p = ev["payload"]
                        if ev["type"] == "ira.delta":
                            if first_text is None:
                                first_text = time.perf_counter() - t0
                            text += p["text"]
                            if speak_task is None:
                                c = first_clause(text, final=False)
                                if c:
                                    seal = time.perf_counter() - t0
                                    speak_task = asyncio.create_task(self.speak(c))
                                    speak_task.seal = seal  # type: ignore[attr-defined]
                        elif ev["type"] == "ira.step" and p.get("kind") == "tool" and p.get("state") == "running":
                            tools += 1
                        elif ev["type"] == "ira.end":
                            lane, metrics = p.get("lane", ""), p.get("metrics", {})
        total = time.perf_counter() - t0
        if speak_task is None and text.strip():
            c = first_clause(text, final=True) or text
            speak_task = asyncio.create_task(self.speak(c))
            speak_task.seal = total  # type: ignore[attr-defined]
        if speak_task:
            sp = await speak_task
            first_audio = speak_task.seal + sp  # type: ignore[attr-defined]
        return {"path": "live", "first_text": first_text or total, "first_audio": first_audio or total, "total": total,
                "chars": len(text), "lane": lane, "server": metrics, "tools": tools}


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(len(xs) - 1, int(k) + 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hub", default="http://127.0.0.1:8787")
    ap.add_argument("--token", default="")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--voice", default="en-US-AvaMultilingualNeural")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    timeout = aiohttp.ClientTimeout(total=600)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        b = Bench(http, a.hub, a.token, a.voice)
        for i in range(a.warmup):  # warm the model, prefix cache and voice connection
            await b.legacy(PROMPTS[i % len(PROMPTS)][1])
            await b.live(PROMPTS[i % len(PROMPTS)][1])
        rows = []
        for rnd in range(a.rounds):
            for i, (name, prompt) in enumerate(PROMPTS):
                order = ("legacy", "live") if (i + rnd) % 2 == 0 else ("live", "legacy")
                for path in order:
                    r = await (b.legacy(prompt) if path == "legacy" else b.live(prompt))
                    r.update(prompt=name, round=rnd)
                    rows.append(r)
                    print(f"{name:13s} {path:6s} first_text {r['first_text']*1000:7.0f} ms  first_audio {r['first_audio']*1000:7.0f} ms  "
                          f"total {r['total']*1000:7.0f} ms  chars {r['chars']:4d}  {r.get('lane','')}", flush=True)
    print("\n== summary (ms) ==")
    print(f"{'prompt':13s} {'legacy audio p50':>17s} {'live audio p50':>15s} {'speedup':>8s} {'live text p50':>14s}")
    summary = {}
    for name, _ in PROMPTS:
        L = [r["first_audio"] * 1000 for r in rows if r["prompt"] == name and r["path"] == "legacy"]
        N = [r["first_audio"] * 1000 for r in rows if r["prompt"] == name and r["path"] == "live"]
        T = [r["first_text"] * 1000 for r in rows if r["prompt"] == name and r["path"] == "live"]
        sp = st.median(L) / st.median(N) if N and L else float("nan")
        summary[name] = {"legacy_audio_p50": st.median(L), "live_audio_p50": st.median(N), "speedup": sp, "live_text_p50": st.median(T)}
        print(f"{name:13s} {st.median(L):17.0f} {st.median(N):15.0f} {sp:7.1f}x {st.median(T):14.0f}")
    L = [r["first_audio"] * 1000 for r in rows if r["path"] == "legacy"]
    N = [r["first_audio"] * 1000 for r in rows if r["path"] == "live"]
    print(f"\nall prompts: legacy first audio p50 {st.median(L):.0f} p95 {pct(L, .95):.0f} | "
          f"live p50 {st.median(N):.0f} p95 {pct(N, .95):.0f} | median speedup {st.median(L)/st.median(N):.1f}x")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump({"rows": rows, "summary": summary}, f, indent=1)


if __name__ == "__main__":
    asyncio.run(main())
