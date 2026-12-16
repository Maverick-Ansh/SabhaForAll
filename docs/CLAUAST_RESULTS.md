# clauAst: results on a real T4

Branch `clauast-ira-nextgen`. Plan by GPT Astra (`docs/CLAUAST_PLAN.md`), code by Claude Opus.
Every number below was measured on a Colab T4 running vLLM 0.33 with Qwen3.5-9B AWQ, with the hub on
the same box (the production layout), using `scripts/bench_ira_latency.py` (paired, alternating order,
6 prompts × 3 rounds after warm-up) and `scripts/stress_ira.py`.

## Speed: time until the companion starts speaking

| | first audio p50 | first audio p95 | first text p50 |
|---|---|---|---|
| Before: one-shot chat, then the cloud voice | 12.7 s | 20.1 s | 2.5–11 s |
| Live turns + clause speech, cloud voice | 6.3 s | 8.9 s | 0.5–1.8 s |
| **Live turns + clause speech + GPU voice** | **2.1 s** | **2.7 s** | **0.5–1.8 s** |

**6× faster at the median, 7.4× at p95.** Where the time went:

- **Waiting for the whole answer.** The old path waited for the full ReAct loop before showing
  anything. Live turns stream the first words in about 0.5 s on the fast lane and 1.7–1.9 s on the
  tool lane.
- **The voice was the biggest hidden cost.** From a Colab box, edge-tts takes 3.5–4.4 s before its
  first byte (the box is far from the voice service). On a laptop the same call takes 0.6 s.
  Kokoro-82M on the same T4 makes a clause in about 160–220 ms plus about 60–100 ms of MP3 encoding,
  using about 830 MB of VRAM beside vLLM. Through the hub that is 195–244 ms per clause, against
  4.1–5.9 s with edge-tts.
- **Speaking clause by clause.** The first clause is sealed after 4–8 words (or after 650 ms), so
  the voice starts while the model is still writing.

What is left of the 2.1 s: first text on the tool lane is the model deciding on tools (prefill and
the first hop), then about 0.25 s of voice. Getting under 1 s would need an instant spoken
acknowledgement while tools run, or a smaller model just for the first hop.

## Stress test (real model, real voice), all passing

| Scenario | Result |
|---|---|
| Barge-in storm: 20 turns 60 ms apart | every stream ended exactly once, only the last survived, next answer's first text 371 ms |
| Reconnect storm: 9 drops mid-answer | 142 events, no gaps or repeats, text equals the snapshot |
| Cancel during a tool step | cancelled in 3 ms |
| 40 clauses at once on the voice | 0 errors; p50 4.4 s, p95 15 s (one GPU, serial) |
| A turn while 20 clauses synthesise | first text 1.5 s, the waited-on clause 2.8 s |
| Hostile input (empty, 60 KB, emoji/RTL, "print your `<think>`") | 400, 413, done, no markup leaked |
| Soak: 30 turns back to back | no latency drift (1.79 → 1.74 s), hub memory flat at 70 MB |

The stress test found one real problem, now fixed. The voice served clauses in arrival order, so a
new turn's first clause waited behind the old queue (6.5 s under load). The priority gate serves the
clause someone is waiting on first and skips abandoned requests. Voice p50 under the flood went from
15.6 s to 4.4 s.

## What was built

- **Staying in character** (`web/js/ira_director.js`). Each persona has an emotional range and
  remaps, a minimum dwell, holds through pauses, and gestures are rationed. Chloe no longer giggles;
  faces no longer flick to idle between sentences. Emotion is inferred per sentence from what was
  said, not from punctuation.
- **Live turns** (`sabha/ira_turns.py`, `web/js/ira_turn.js`). SSE with replay on reconnect, cancel,
  barge-in, request-id dedupe, a fast lane and a tool lane, and hidden reasoning stripped across any
  chunk split.
- **Live walkthrough** (`web/js/ira_trace.js`). Every context read, model hop and tool call is a row
  that changes state in place. Long web searches show their phases as indented rows: the query angles
  as chips, the sites being read, the gap the critic is chasing, round 2.
- **Writing when she notes something** (`web/js/ira_body.js`). A committed memory write is written
  on a pad at the stage edge, letter by letter, with a pen. Her eyes drop to the pad and come back up
  (more often while talking), with a small nod per stroke and a tick when done. Duplicates are never
  drawn.
- **GPU voice** (`sabha/tts_kokoro.py`). Kokoro beside vLLM, with word timings driving the visemes, a
  priority gate, and edge-tts as the automatic fallback. Colab/Kaggle boxes install and start it by
  default (`SABHA_GPU_VOICE=0` opts out). The install is pinned so it cannot move vLLM's packages.
- **Page watches** (`sabha/ira_poll.py`). Watch one URL every 30 s or more with no model calls:
  conditional GET, a focused region (keyword or `/regex/`), clock-masking, "appear"/"disappear"
  triggers, backoff, and alerts limited to one every 5 minutes. Ira's `watch_page` tool sets one up
  from chat.

## Not done yet (honest list)

- **Hands.** The painted avatars are head-and-shoulders portraits, and four of them have crossed
  arms. Real hand movement needs new art: the SDXL-inpainting + 2.5D rig pilot in the plan, which
  needs the T4 with vLLM stopped. The writing receipt and the glance work today without it, and
  the same `onWriting` beats will drive a hand when the art lands.
- **Extended Scout waves** (3+ rounds, background long searches) and **studio actions** (Ira driving
  other Sabha tabs beyond her existing tools) from the plan.
- **Browser check.** The new UI pieces (trace chips, pad, glance) are unit-tested against a fake DOM
  but have not been looked at in a real browser yet.
- `tests/test_provision.py` fails on Windows on `main` as well: a subprocess-encoding problem in that
  test, not in this branch.

## "100× better"?

No single number supports 100×. Measured honestly: speech starts **6–7× sooner**, the voice itself is
**16–20× faster** on the box, first words show **3–10× sooner**, and the slow tail (p95) fell from 20 s
to 2.7 s. The bigger change is qualitative: you can see what Ira is doing while she does it, interrupt
her, watch a page in real time, and she stays in character. 10× on the time to speak is within reach
with an instant acknowledgement during tool calls. 100× is not a meaningful claim for this pipeline.
