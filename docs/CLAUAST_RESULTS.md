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

- **Third review:** Astra passed the art (one continuous sleeve; a faint highlight and a 1 px edge,
  neither blocking) and held the release, narrowly, on:
  - the pen over crossed arms: with the rig 850 ms late the pen came in at 1400 ms (the wait timed out
    and brought it anyway) with the arms open at 1655 ms; and switching Aria to Ira mid-note showed
    Ira writing with her arms crossed
  - two bugs in the browser voice that takes over when a clip fails: clauses already fetched ahead
    were lost, and a clause pushed during the hand-over was spoken over the audio still playing (the
    session's end then cut that audio's gain)
  - smaller ones: a 1 ms floor on the brake still let an arm a hair from the bottom run under it
    (8 frames "lowering" at 0), the fade check let a slow rise through, and the rig script saved its
    preview before its checks

  All are fixed, each with a test that fails on the old code. The pen is now asked for before every
  stroke and when the hand changes. Hands taken back mid-line take the pen with them, and the line
  waits. A wait that times out completes the line without the pen, so the pen is never drawn over
  arms that are not free. The speech engine moved to its own module (`web/js/ira_speech.js`). It keeps a
  cursor of the first clause not yet on the audio clock, and it holds the browser voice, and the
  session's end, until the audio already scheduled has played. A synthesis call that throws counts as
  an error, and an utterance that both errors and ends moves on once. The brake has no floor, the fade
  check compares each sample with the lowest above it (the rig script uses the same rule), and a
  refused cut's preview is saved as `.rejected`.

- **Fourth review:** Astra confirmed every fix from the third review, including speech order across 39
  more failure sequences, and passed Aria's motion. It held the release, narrowly, on the pen once more.
  The pad trusted a readiness that did not match what was drawn:
  - Zara and Tara, painted with crossed arms and with no rig to open them, got a pen at 27 and 67 ms.
  - Ira got one when her rig answered 503.
  - On the Canvas 2D fallback, which draws the crossed painting whatever the rig says, the pen showed
    for 84 samples.
  - Reduced motion switched on mid-line recrossed her arms at once, but the pen stayed for 302 ms.

  Smaller findings: a cancelled utterance's late error closed the next one's mouth, the 1.4 s wait counted
  timer callbacks rather than time (2,962 ms under load), a faint see-through seam ran up Aria's cuff
  (25 px under 75 % opacity), and the documented speeds tied every random draw together.

  All are fixed, each with a test that fails on the old code:
  - **Busy hands:** the stage knows which companions are painted with busy hands: Ira, Zara and Tara
    with crossed arms, Chloe with a folder, Sora with a tablet, Maya with clasped hands. For them,
    `handsState` in `ira_body.js` gives free hands only when a crossed rig is posed by the WebGL
    renderer and open. With nothing on screen that can free them, the note is completed without the
    pen.
  - **Same-frame recheck:** the stage tells the pad on the frame readiness, penless or reduced motion
    changes, so the pen leaves, or the line completes, before that frame is drawn.
  - **Speech:** a superseded utterance no longer touches the live one.
  - **Wait:** the wait runs on a clock.
  - **Cuff seam:** at the cuff, the hand now fills whatever the forearm's soft edge leaves. The rig
    script measures see-through pixels inside the moving arm along the lift and refuses a seam.
  - **Speeds:** the speed test sets each random draw at either end of its range on its own, and adds
    gestures asked for again mid-flight.

- **Fifth review:** Astra confirmed the fourth review's cases (zero pen frames where the old code had
  51–77) and held the release, narrowly, on:
  - **Elena:** her fingertips rest on her other sleeve, a partly crossed pose, and she still got a pen
    (31 frames).
  - **Destroy:** destroying the pad mid-wait or in a line's closing pause left its notes unsettled
    for good, and could tell the avatar twice that writing was over. This predates this branch.
  - **Re-raise:** a re-raise reached 517.9°/s for Aria, not 492. Only the fourth draw sat at its top,
    and the test fell back to 0.5 after twelve draws, while a re-raise uses about twenty.
  - **Late deadline:** hands taken back mid-line started the 1.4 s wait at the next stroke, not when
    they were taken (1,800 ms).
  - **hold() and paused swaps:** a `hold()` of the presenting arm left the pen in, and a switch made
    while the stage was paused granted the pen before the new companion was drawn.
  - **Between checked poses:** 1–2 px under 75 % opacity remained at lift positions the seven checked
    poses missed.

  All fixed:
  - **Elena** is in `BUSY_HANDS`.
  - **Destroy** settles the line in progress, including its closing pause, exactly once. Queued notes
    then settle at once without new timers, and the avatar is told writing is over only if it was not
    already.
  - **The wait** counts from the moment her hands were taken.
  - **Readiness** is worked out from the pose the frame draws, `hold()` included, and only by a frame
    drawn with the new companion.
  - **The speed test** sets every draw: all at one end, or all but one. It asks again every 17th frame
    plus Astra's own case. The true worst case, found by a 40 s search of every frame, is 517.9°/s for
    Aria and 497.9°/s for Ira, inside the 520 ceiling.
  - **The seam check** samples 41 points of the lift. It tolerates at most 3 px no lower than 50 %
    opacity, which is what a notch in the outline leaves as it closes while the hand foreshortens:
    1 px at 60–75 % at a few points. The old cut's seam (5–31 px at 42–53 %) fails it on both counts.

- **Sixth review:** Astra confirmed the fifth review's fixes: 83 tests pass, Elena is penless on both
  renderers, holds and the paused switch work, the speeds reproduce, and 270 GPU samples read 0 %.
  Astra held the release on:
  - **The seam check posed the wrong arm:** it posed the arm along the nominal lift, but the page also
    adds the hand's lag, the elbow's give and each gesture's variation. On live poses, Aria's cuff
    showed 8 px down to 40 % opacity (s .616) and 7 px down to 48.9 % (s .82). The real canvas showed
    6 adjacent pixels at 52.9 %.
  - **A tolerance blind to place:** up to 3 px above 50 % were excused anywhere, so a 3 px scratch
    Astra planted at (111,388)–(113,386), at 68–70 %, passed.
  - **Destroy from inside a writing callback** told the avatar twice that writing was over.
  - **A brief recovery kept a stale deadline.** With hands lost at 230 ms, back at 260 and lost again
    at 590, the line completed at 1,640 ms. Hands flapping every 100 ms left a line unfinished after
    6.2 s.
  - **A raw frame override,** `hold({ frame: { cross } })`, bypassed readiness.
  - **The speed test's regression frame was one early:** frame 351 gives 517.83°/s, but the worst is
    frame 352 at 517.88°/s. Its `fastest > 515` was already met by the sweep alone.

  All fixed:
  - **Live poses:** `scripts/arm_poses.mjs` runs the page's own planner (`ira_arm.js`) through 26
    scripts and records every pose it draws: 2,253 for Aria, 2,167 for Ira. The scripts cover each
    draw at either end, six speech seeds and Astra's fast re-raise. The rig script checks the seam on
    every one of these poses.
  - **A sharper test:** a seam is a pixel inside the arm's outline that lets more than 25 % of the
    stage through while, within 3 px on both sides (along a row, a column or a diagonal), the arm is
    90 % or more opaque. That is a valley, not an edge. On the fifth review's layers it finds 168 bad
    poses, the worst 8 px at 39.6 %, which reproduces Astra's numbers.
  - **Excused only where declared:** the one pixel excused is on a crease in Aria's outline at
    (87,383), declared in the rig with its radius and a floor of 70 %. Nothing else is excused.
  - **The check tests itself:** it must catch scratches planted in the hand, wherever the hand has a
    spot for them. Astra's own scratch, at her exact pixels on Aria, is caught in 30 of 2,253
    live poses. One in front of the wrist is caught in 775 of 2,253 for Aria and 200 of 2,167
    for Ira. If the check misses one, the cut is refused.
  - **Aria's cut:** her hand now runs 12 px under the cuff (it was 4) but stops 1 px inside the
    sleeve's outline, so no skin shows outside the sleeve, where Astra found the notch at (87,382).
  - **Found along the way:** the hand foreshortened behind the wrist too, which pulled the part under
    the cuff out from beneath it as she lifted. It now foreshortens only in front of the wrist, in the
    shader, in `ira_arm.js`'s hand outline and in the rig script alike.
  - **Result:** 0 seams in all 2,253 live poses for Aria (1 px excused on the declared crease) and in
    all 2,167 for Ira. Re-cut from the same art, both companions' layers and rigs come out
    byte-identical to the committed ones.
  - **Destroy:** the pad checks for closure after every callback it makes, schedules nothing once
    closed, and tells the avatar exactly once.
  - **The deadline** is cleared when her hands come back and set whenever they are not free, pen in or
    not. A line that makes no stroke progress for 2.8 s (twice the wait) completes at once.
  - **Readiness comes from the final frame,** after `hold()`'s frame overrides.
  - **Found along the way:** the arm and cross planners wrote each pose into the frame's previous
    object, which after a `hold({ frame: { arm } })` was the caller's own held object. The planner's
    pose (arm down) replaced the held one on every tick, and readiness took the override for the
    planner's arm. Each planner now has its own object.
  - **The speed test** includes frame 352 and asserts its measured 517.88°/s.

## Art status

| Companion | Body art | State |
|---|---|---|
| Ira | rest torso, presenting hand (76°), crossed forearms, pen hand | jointed arm and uncross live |
| Aria | rest torso, presenting hand, pen hand | jointed arm live. Her v5 explain (seed 7) keeps the camel sleeve continuous. The hand is cut with its own outline (the jacket is close to her skin), runs 12 px under the cuff but never into the sleeve's outer pixel, and fills whatever the forearm's soft edge leaves there. Over all 2,253 poses her planner draws, the joint shows no pale ring, gap or see-through seam |
| Meera | pen hand | |
| Zara | four rest torsos | sleeves come out stiff and boxy; not picked. Painted with crossed arms and no rig to open them: her notes are completed without the pen |
| Diya, Chloe, Sora, Maya, Elena, Tara | none yet | Maya, Chloe and Sora need their own guides (clasped hands, a folder, a tablet); the other pen hands came out flat or sleeveless. Tara (crossed arms), Elena (partly crossed), Chloe, Sora and Maya are painted with busy hands, so their notes are completed without the pen |

How the frames got here: Astra's review of v3 passed none of 13 frames (shoulders moved, gold
hardware appeared, a seam where the arms began, the hand read as a wave). v5 answers it: one neutral
rest torso per crossed companion, the presenting hand at 72–80° (Astra's range, three compared),
feathered colour matching, the hand repainted alone at four times the resolution. Ira's v5 rest and
explain frames are the first to keep her shoulders, hair and jacket intact.

The motion checks from Astra's spec are tests (`tests/ira_arm.test.mjs`, 29 tests):
- **One speed peak:** the forearm's speed has a single broad peak of 429–483°/s (ceiling 520), with
  the wrist at 581–643 px/s (ceiling 800). This holds with each of the first eight random draws at
  either end of its range independently: lift time, place to land, pitch.
- **Aria's path:** her shorter forearm swings through 157°, so her path's middle points are fitted to
  one whose angle advances evenly. That gives 388–489°/s, the wrist at 380–421 px/s, and fingertips
  15 px or more from the edge.
- **Asked again mid-flight:** a gesture asked for again while the last one lowers peaks at 497.9°/s
  for Ira and 517.9°/s for Aria, the worst found by searching every frame with every draw at either
  end. It is inside the 520 ceiling, but only just for Aria.
- **Every rig:** every companion with an arm rig is held to the same limits.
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
- **No overrun at the end:** a gesture asked for a hair above the bottom, then writing, across 1,554
  timings: at most the one closing frame at 0 (Astra's case had 8).
- **Fades:** every rig's baked fade passes the page's check; one that brightens slowly lower down
  does not.

The note pad (`tests/ira_body.test.mjs`, 28 tests) checks every 10 ms that a pen is on the pad only
while her hands are free. It covers:
- a slow load
- a companion switch mid-note
- readiness lost mid-line, acted on in the same call, with the wait counted from then
- penless companions
- a wait under timers that fire three times late
- destroy while waiting, writing or in the closing pause
- destroy from inside the writing callback, on the first stroke or the last (told exactly once, no
  timer left)
- hands back for a moment inside the first stroke's gap (the wait counts from the last loss)
- hands flapping every 100 ms (the line completes within 2.8 s)

The stage's readiness (`handsState`) is checked against a table covering Zara, Tara, Elena, a failed
rig and the 2D fallback. The speech engine
(`tests/ira_speech.test.mjs`, 8 tests) runs against a fake audio clock and a fake browser voice. It
checks the hand-over order with clauses fetched ahead, a push during the hand-over, no audio context
(none, or autoplay blocked), synthesis errors, stops, and a cancelled utterance's late error. The
engine before the fixes fails 5 of the 8.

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
- **After the third review:**
  - **Slow load:** with Ira's rig held back 850 ms and a note asked for on the first frame, no pen
    shows over crossed arms in any sample. Her arms open at about 2.0 s under SwiftShader, and the
    line is completed without the pen.
  - **Switch mid-note:** Aria is writing and is switched to Ira. Aria's pen leaves in the same sample
    Ira appears (4.37 s), and no stroke is written while Ira's arms are crossed. Ira's arms open at
    6.25 s, her own hand brings the pen back 15 ms later, and the line finishes.
  - **Clause fails:** with clause 2 failing and one more pushed during the hand-over, the browser
    voice starts only after the 1.6 s clip has played. It speaks all four remaining clauses in order,
    and the session then ends.
  - **Aria's arm:** her arm runs raising, held, lowering, down, and arrives in about 0.85–0.97 s. Read
    back from the canvas at rest, mid-lift and at the top, her hand comes out of the cuff cleanly.
- **After the fourth review**, sampled on every animation frame:
  - **Painted busy hands:** Zara, Tara, Chloe, Sora and Maya show no pen in any frame; each note
    completes once her art is known.
  - **Failed rig:** Ira with her rig answering 503 shows no pen and completes at 93 ms.
  - **Canvas 2D fallback:** Ira shows no pen and completes at 72 ms.
  - **Reduced motion:** switched on just after Ira's pen came in, her arms recross and the pen leaves
    on the same frame.
  - **Earlier checks:** the slow load, the switch mid-note, the failed clause and Aria's lift still
    pass.
  - **Aria's cuff:** in the shader at the top of the lift, her cuff has 1 px under 75 % opacity,
    down from 20.
- **After the fifth review:**
  - **Elena:** no pen in any frame; her note completes at 1.6 s, once her art is known. Zara, Tara,
    Chloe, Sora and Maya still show none.
  - **hold():** Aria's presenting arm held up mid-note: the pen is off for all 40 held frames and
    returns on release.
  - **Paused switch:** Ira paused, switched to Diya, then a note: no pen while the canvas still shows
    Ira, and the line completes at the deadline.
  - **Earlier checks:** reduced motion, the 2D fallback, a 503 rig, the slow load, the switch mid-note
    and the failed clause all still pass.
- **After the sixth review:**
  - **Aria's cuff in the real shader:** 48 live poses were held, Astra's two frames among them. The
    plate was blanked and the arm's opacity read back from the canvas. There are 0 seams. With the
    fifth review's hand layer, 20 of the 48 show one (worst 5 px at 63.5 %). Inside the arm the canvas
    matches the rig script's model to a median of 0.04 in opacity. Just outside the outline it draws
    up to 0.14 more, because the GPU picks a softer mip for the foreshortened hand. That blur can hide
    a seam but never make one, so the script's sharp model is the stricter of the two.
  - **Held frames:** Ira is writing with her arms open when a snapshot of her crossed arms is held.
    The pen is off for all 4 s, the held pose is drawn unchanged, and the line completes without the
    pen at 1.4 s. The same holds for Aria with a raised arm held. With the planner writing into the
    held object, as before, the held cross was overwritten in 53 of 54 frames and the pen showed in 41.
  - **Earlier checks:** the busy companions (Elena included), a 503 rig, the 2D fallback, `hold()` of
    the arm, the paused switch, reduced motion, the slow load, the switch mid-note, the failed clause
    and Aria's lift all still pass. All of it ran on SwiftShader, with the laptop's GPU at 0 %.

## Not done yet (honest list)

- **The jointed arm for the other eight.** See the art status above. Each needs approved frames and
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
