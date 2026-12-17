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

- **Instant acknowledgement** (`sabha/ira.py`, `sabha/ira_turns.py`). A tool turn opens with a
  short in-persona line ("On it.") the moment it starts, so there is sound while the first model hop
  runs. The lines are pre-synthesised on the GPU voice once its `/health` answers. If the model then
  opens with its own acknowledgement, that sentence is dropped, but only when it is nothing more than
  an acknowledgement ("Sure, your flight is at 6." is kept).
- **Long searches that report back** (`sabha/web_research.py`, `sabha/scout_jobs.py`). Scout's
  `extended` depth runs wave after wave (6 by default, up to 8) inside hard budgets (10–15 min, 18
  queries, 30 pages). It stops early when the critic has enough, when two waves in a row find nothing
  new, or when a budget runs out, and it records why. It runs detached: Ira gets a receipt at once,
  at most two run together, cancel keeps what was found, and the owner is told in chat, on the bus
  and on their phone when it ends.
- **Running work across Sabha** (`sabha/ira_actions.py`). `studio_list`, `studio_start`,
  `studio_status` and `studio_stop` over a closed list: long searches, page watches and research
  runs. Each goes through the same manager as the app's own buttons, so their limits hold for her
  too, and each step in the walkthrough opens its place (the report, the Research tab).
- **Her body and hands move like a body** (`web/js/ira_arm.js`, `web/js/ira_avatar.js`,
  `scripts/avatar_arm_rig.py`, `scripts/gen_avatar_body.py`). The arm is a jointed rig, not a
  cross-fade between pictures: the forearm is pinned at the elbow and the hand at the wrist, and the
  wrist travels a curved path up from under the frame into an open, palm-up offer. The forearm
  shortens on the way (it points at you), the hand turns a moment behind it, the palm lands about
  55 ms before a stressed syllable (looked ahead in the voice's envelope), overshoots 2–3 px and
  settles, lifts a little on stressed words while held, and drifts slowly so it never freezes.
  Companions with crossed arms keep their crossed idle and uncross as they start to talk: the front
  forearm swings down first, the rear one 90 ms later, the upper arm turns in about the shoulder;
  they cross again after 8–12 s of quiet. Every change of course is continuous: an arm turned round
  mid-flight (writing starts, speech returns during a recross, a gesture is asked for again while it
  lowers) brakes to a stop over about 100 ms and sets off again from rest, instead of reversing in a
  frame. While she writes a note her arms come down first, then the pad draws her own hand holding the
  pen, its nib on the end of the line. The art is made on the T4 with
  SDXL inpainting (only the arm that moves is repainted), then cut into layers with the joints
  measured on the painting.

## Reviews by Astra

GPT Astra reviewed the code and the art, not just the plan.

- **Code:** 14 findings (acknowledgement echo cases, warming on the cloud voice, gestures with
  missing art, a reloaded avatar keeping the old hand, cancel and budget edges in long searches).
  All 14 are fixed and each has a test.
- **Art, v2:** no pose frame passed. Bodies changed clothes, hands came out as mittens, the neck
  read as a seam, hair was cut, and the crossed arms showed through mid-blend. Its two best pen
  hands (Ira, Aria) ship as hand-only rigs. The generator was rebuilt from its notes (v3).

- **Motion spec and review:** Astra wrote the motion spec the rig follows (curves, timings,
  follow-through, choreography, acceptance checks), then reviewed the rig and said not to ship it:
  - the crossed sprites kept the frame's painted fade, so the shirt and the hidden sleeve showed
    through them
  - the front sprite carried 103 px of the other hand's fingers
  - the shoulder bend folded the jacket onto itself
  - the hidden sleeve was a thin straight ribbon
  - a lift cut short by writing ran to 588°/s and past the end of its path
  - dense speech never got a gesture
  - turning reduced motion on mid-gesture did not stop it
  - a requested gesture fought writing
  - the pen appeared while her arms were still crossed

  All of these are fixed and each has a test. Its suggested path, a 2 px variation and a contact
  shadow at the cuff are in.

- **Second motion review:** Astra approved the presenting gesture and its motion path, measured
  independently (429–475°/s, 18.8 px clearance, the 1.5 s hold in WebGL), and held the release for:
  - a pale wedge where neither crossed forearm covered the hidden sleeve (346 px, up to 100 % opacity
    under the tucked hand)
  - the pen appearing 7 ms after a note began on a cold load, before her crossed arms had rendered
  - browser speech after a failed audio clip never getting an arm beat (a stale clip hid them)
  - a second change of course while braking dipping the path to −0.047, the arm "lowering" at 0 for
    417 ms
  - reduced motion switched on while a note waited for her hands
  - smaller ones: files written before the fold check, the offline contact shadow darkening alpha,
    the no-fade setting dividing by zero, a stationary start counting as a move, and a clearance test
    whose speech never lifted the arm

  All are fixed, each with a test or a probe that fails on the old code. The rear sprite now owns the
  sleeve under the tucked hand and the whole run of the hidden sleeve (0 uncovered px; the rig script
  refuses to write if any appear), and the hidden sleeve starts where the painted one is (446, 45 px
  wide). Two more seams found on the way are gone too: the edge clean-up lightened the shadow round the
  tucked hand into a pale rim, and the front forearm carried a strip of the shadow it casts on her jacket.

## Art status

| Companion | Body art | State |
|---|---|---|
| Ira | rest torso, presenting hand (76°), crossed forearms, pen hand | jointed arm and uncross live |
| Aria | pen hand | v5 explain painted a bare forearm (her camel jacket is close to her skin); the guide now paints a darker sleeve and a cuff band, and the sleeve comes out continuous |
| Meera | pen hand | |
| Zara | four rest torsos | sleeves come out stiff and boxy; not picked |
| Diya, Chloe, Sora, Maya, Elena, Tara | none yet | Maya, Chloe and Sora need their own guides (clasped hands, a folder, a tablet); the other pen hands came out flat or sleeveless |

How the frames got here: Astra's review of v3 passed none of 13 frames (shoulders moved, gold
hardware appeared, a seam where the arms began, the hand read as a wave). v5 answers it: one neutral
rest torso per crossed companion, the presenting hand at 72–80° (Astra's range, three compared),
feathered colour matching, the hand repainted alone at four times the resolution. Ira's v5 rest and
explain frames are the first to keep her shoulders, hair and jacket intact.

The motion checks from Astra's spec are tests (`tests/ira_arm.test.mjs`, 26 tests):
- **One speed peak:** the forearm's speed has a single broad peak of 429–475°/s across the lift
  times (ceiling 520), with the wrist at 581–643 px/s (ceiling 800).
- **Cut short:** a lift cut short anywhere by writing stays inside both limits and never runs past
  the held pose.
- **Edge clearance:** the fingertips stay 18.8 px or more from the frame edge, measured with the
  hand's real outline at the extremes of the variation (floor 12).
- **Dense speech:** a stress every 500 ms still gets gestures, each landing 20–110 ms before a stress.
- **Reduced motion:** turning it on mid-gesture puts the arm down and the arms crossed at once.
- **Writing:** writing beats a requested gesture.
- **Recross:** speech during a recross turns it round within the brake.
- **Two changes of course:** a gesture asked for while lowering, then writing a frame later, never
  dips below the bottom of the path (a command during a brake keeps the brake; a move the arm is
  already making is never planned past its end).
- **Speech while held:** in the clearance runs most seeds gesture while she talks and ride stressed
  words with accents, so the speech part is really exercised.

## Checked in a real browser

The hub with the new UI ran in a browser: the renderer is on the GPU, Ira's pen hand loads from her
rig, a companion with no pose art ignores the explain gesture instead of blending nothing, and
switching companions in the middle of a note swaps the pen to the new companion's hand (or the drawn
pen when she has none). No console errors.

The jointed arm was checked the same way, in the real WebGL renderer, after Astra's fixes:
- **Uncross:** Ira loads crossed, and a gesture uncrosses her. The front forearm starts at ~160 ms
  and the rear at ~260 ms; both are down by ~680 ms.
- **Lift:** the arm sets off at ~700 ms and the palm arrives at ~1.48 s.
- **Hold and lower:** it holds the requested 1.5 s from arrival, then lowers in ~880 ms.
- **No jumps:** the largest step in a frame is 0.041 of the path.
- **Frozen frames:** at points along the lift and the uncross, the crossed state shows no shirt
  through the forearms, the jacket is not pinched, and the hidden sleeve is a curved sleeve.

Since the laptop's GPU is off-limits, page checks run in headless Chrome with the GPU disabled and
WebGL on SwiftShader (the CPU); the NVIDIA GPU stayed at 0 % and 0 MiB throughout:
- **Pen on a cold load:** a note asked for on the first frame. Before the fix the pen came in at
  26 ms, before her body art had loaded, and stayed while her arms were crossed. Now it comes in at
  936 ms, after both arms are down (911 ms). Aria, with no arm rig, gets it at 211 ms.
- **Browser voice after a failed clip:** the first clause plays as audio, the next fails over to the
  browser voice. Before the fix her arm never rose on its word beats; now it rises and holds.

## Not done yet (honest list)

- **The jointed arm for the other nine.** See the art status above. Each needs approved frames and
  its joints measured; Ira's took one GPU run once the generator was right.
- **A painted transit hand and lighting on the moving arm** (Astra's spec): today the one hand is
  foreshortened while it travels, and the sleeve keeps its painted light as it turns.
- **Instant acknowledgement on the T4.** It is built and tested, but not yet re-measured on the box,
  because the GPU was running SDXL for the art.
- `tests/test_provision.py` fails on Windows on `main` as well: a subprocess-encoding problem in that
  test, not in this branch.

## "100× better"?

No single number supports 100×. Measured honestly: speech starts **6–7× sooner**, the voice itself is
**16–20× faster** on the box, first words show **3–10× sooner**, and the slow tail (p95) fell from 20 s
to 2.7 s. The bigger change is qualitative: you can see what Ira is doing while she does it, interrupt
her, watch a page in real time, and she stays in character. 10× on the time to speak is within reach
with an instant acknowledgement during tool calls. 100× is not a meaningful claim for this pipeline.
