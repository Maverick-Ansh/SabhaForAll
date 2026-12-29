# Porting Freefall's Fast Continuous Control Loop to Sabha Skydive

Status: research & port design (branch `skydive_sabha`, read-only audit of Freefall v0.4.0 at `C:\Users\ANSH\freefall-src\repo` and Skydive at `C:\Users\ANSH\SabhaForAll-skydive`).

Target GPU box for this work: **single Google Colab NVIDIA L4 (24 GB / ~22.5 GiB usable VRAM, Ada Lovelace `sm_89`, native `bf16`, `FP8`, and FlashAttention-2)**. *(Note: `docs/SKYDIVE.md` §2/§11 still records earlier Kaggle 2x T4 baseline measurements; this port plan targets the 1x L4 24 GB box and flags L4-specific measurements for Astra in Section 6.)*

Attribution: **Freefall** is MIT-licensed (`C:\Users\ANSH\freefall-src\repo\LICENSE`). Any code ported from Freefall into Skydive should retain MIT attribution in module headers or `THIRD_PARTY_NOTICES`.

---

## 1. Freefall's Loop, as It Really Works

Freefall feels fast not because its planner LLM is magical, but because it **eliminates synchronous barriers between capture, planning, safety, execution, and verification**, and **bypasses the LLM entirely** for trivial commands.

```mermaid
flowchart LR
    C[Client capture<br/>change-gated JPEG + meta + AX table] -->|WS binary + JSON| R[FrameRing<br/>capture/ring.py]
    U[User text / voice] --> I{Instant grammar?<br/>instant.py}
    I -->|match ~1 ms| G
    I -->|no match| P[Planner SSE stream<br/>providers/openai_compatible.py]
    R -->|newest frame, 0 ms wait| P
    P -->|chunks| SG[StreamGuard -> LineParser<br/>brain/stream_guard.py, commands.py]
    SG -->|complete line immediately| A[Overlapped gate.assess<br/>safety/gate.py]
    R -->|mid-stream frame diff| RW[_replan_watch<br/>brain/loop.py]
    RW -.->|needs_replan >= 0.6| P
    A --> Q[Ordered dispatcher queue<br/>brain/loop.py:_turn]
    Q --> G[SafetyGate.finalize + WireSink<br/>server/dispatch.py]
    G -->|computer.commands| E[Client executor]
    E -->|fresh frames| R
    R --> S[ActOrWait settle<br/>brain/settle.py]
    S --> ED[Overlapped _early_done + next _turn<br/>brain/loop.py:_run]
```

### 1.1 Mechanism-by-mechanism breakdown (verified in Freefall source)

1. **Continuous, change-gated screen stream + timestamped ring buffer**
   - **Code:** `capture/gate.py:70-139` (`ChangeGate.check`), `capture/ring.py:19-223` (`FrameRing`, `shows_after`), `server/session.py:891-973` (`Session.media`).
   - **How it works:** Instead of requesting a screenshot on every turn, the client continuously pushes JPEG frames (binary header `>BdI`: kind, client timestamp, seq) followed by a metadata JSON frame (`captured`, `changed_rect`, `windows`, scale/region) and an accessibility `ElementTable`. `ChangeGate` uses a 3-tier filter: (1) exact grayscale byte equality (free idle skip), (2) 96x60 thumbnail mean abs diff (`threshold=1.5`), (3) 4x4 cell max diff (`local=6.0`) with a caret-blink filter (`<=4x48 px` ignored) and computes `changed_rect`. A `heartbeat_s=2.0` guarantees liveness even on a static screen. `FrameRing` stores the last `ring_size` frames (`maxlen=8`) and wakes async waiters via `loop.call_soon_threadsafe`. `shows_after()` compares client capture timestamps against the client's action-post timestamp (`captured > client_t`) so a frame captured before an action is never mistaken for its effect, even if it arrives late.
   - **Latency win / cost:** Eliminates the entire on-demand capture + encode + upload round-trip from the critical path before a planner call. In `BENCHMARKS.md` (offline stub, 0 ms model), `frame age` is already ready in the ring (~102 ms median), and `search` action p50 overhead is 7 ms (26 ms for a pixel click). Cost: background CPU/bandwidth for continuous capture; mitigated by change gating (0 frames sent when idle except 0.5 fps heartbeat).

2. **Streaming HTTP pooling + SSE line-by-line parsing & dispatch**
   - **Code:** `providers/_http.py:55-156` (`client`, `warm`, `finish_later`), `providers/_http.py:258-340` (`sse_json`), `providers/openai_compatible.py:92-135` (`OpenAICompatibleProvider.stream`), `brain/stream_guard.py:32-127` (`StreamGuard`), `commands.py:931-1042` (`LineParser`), `brain/loop.py:8772-9235` (`Brain._turn`).
   - **How it works:**
     - Persistent pooled `httpx.AsyncClient` with `KEEPALIVE_S=120.0` (`_http.py:42`). After `data: [DONE]`, `finish_later()` drains the trailing chunked terminator in a background task so the TCP/TLS connection returns to the pool without blocking the caller (`_http.py:135-169`).
     - The planner prompt (`brain/prompt.py:57-109`) instructs the model to emit **one command per line, no prose, up to 6 confident steps per turn** (e.g., `click #5`, `type #5 "hello"`, `press return`).
     - As each SSE text delta arrives in `_turn` (`loop.py:9113-9162`), `StreamGuard.feed()` deduplicates/reorders chunks and detects stream restarts/divergence. `LineParser.feed()` skips `<think>...</think>` blocks (`commands.py:977-986`), strips markdown/bullets, validates coordinates (converting `norm1000` to pixels via `grid_to_frame` at `commands.py:905-928`), and emits `Command` or `Rejected` **the instant `\n` arrives**.
     - `handle()` (`loop.py:9019-9106`) immediately pushes `(cmd, ActionTiming, assessment_task, plan)` onto `queue` (`asyncio.Queue`). A single concurrent `dispatcher()` coroutine (`loop.py:8930-8980`) drains `queue` in order and executes line 1 while the LLM is still streaming line 2. A `Rejected` line skips all subsequent lines in that reply (`loop.py:9029-9043`).
   - **Latency win / cost:** Saves full generation time of lines 2..N before line 1 executes, **and** collapses N-step sequences (e.g., focus + type + Enter) into **1 planner call instead of 3**, saving `(N-1) * (prefill + TTFT + settle)` seconds. In `BENCHMARKS.md`, `loop-search` (type + press Search) finishes in **1 planner call** (2,232 ms total with a 1,200 ms stub model). Cost: must guard against stale targets on lines 2..N if line 1 unexpectedly changes the screen (`server/dispatch.py:114-137` `stale()` pixel-patch check + client element re-verification).

3. **Overlapped safety assessment + fast-path allow + first-press prefetch**
   - **Code:** `brain/loop.py:9099-9104` (spawning `asyncio.create_task(self.gate.assess(...))` during streaming), `brain/loop.py:9237-9258` (`_prefetch_first_press`), `safety/gate.py:4811-4836` (`fast_field`, `fast_allow`), `safety/gate.py:4918-5111` (`prefetch_risk`, `risk`, `assess`), `server/dispatch.py:150-245` (`WireGate`).
   - **How it works:**
     - The moment a line finishes streaming, `gate.assess()` starts concurrently as an `asyncio.Task` while earlier lines execute and later lines stream.
     - **Fast path (`fast_allow`):** `press #N` or single-line `type #N "..."` into an ordinary named non-password text field skips the remote decider completely (runs in microseconds).
     - **Hard rules & name floor:** Deterministic deny rules (`DENY_TEXT`, `WINDOWS_DENY_TEXT`), always-ask rules (passwords, payments, quit/close combos), and element-name risky-word floors run locally and can never be overridden by a low model risk score (`safety/gate.py:5055-5111`).
     - **Target feedback overlap:** In `BENCHMARKS.md` ("Target shown while the safety check decides"), showing the target pointer before the 400 ms safety check cuts perceived pointer latency from 2,435 ms to 2,030 ms.
   - **Latency win / cost:** Overlapping `assess` with streaming and execution hides risk-check latency behind earlier commands; `fast_allow` saves ~400 ms per ordinary element type/focus (`BENCHMARKS.md`: `search` action p50 is 1,194 ms vs `click` 1,660 ms with a 400 ms decider). Cost: concurrent tasks must still finalize stateful checks (held keys, typed line buffer, confirmation prompts) strictly in order inside `dispatcher()` via `gate.finalize()` (`server/dispatch.py:234-245`).

4. **Instant command grammar (no model call)**
   - **Code:** `instant.py:1-719` (`match`, `button_name`, `named_control`, `plan`), `server/session.py:2486-2580` (`run_instant`).
   - **How it works:** Before calling the planner, `instant.match()` matches simple unambiguous utterances (`scroll up/down [N|page]`, `again`, `a little more`, `next/previous tab`, `zoom in/out`, `find/back/forward/reload/new tab/undo` when `is_browser(app)`, `press <chord>`, `click`, `type <text>`, `open <app|folder|domain>`, and `press/click <exact unique button name>` via `named_control`). A match produces standard command lines and runs through `b.raw(lines)` using `NoModel()`, passing through the **exact same `SafetyGate` and mode checks**. Anything with task-like conjunctions (`_TASKY`: `and`, `then`, `into`, `for`, etc.) returns `None` and falls through to the planner.
   - **Latency win / cost:** `README.md` / `BENCHMARKS.md`: **24 ms p50 / 33 ms p95** end-to-end (4–6 ms from release with 0 ms STT, 0 planner calls, 0 frames sent). Cost: ~700 lines of carefully scoped regexes; false positives prevented by conservative fallthrough to the planner.

5. **Fast decision lane (`decide/`) + mid-stream replan + overlapped `early_done`**
   - **Code:** `decide/base.py:93-260` (5 typed questions: `addressed_to_agent`, `target`, `step_done`, `risk`, `needs_replan` + 3 wait questions `page_loading`, `sheet_opening`, `agent_acting`), `decide/local.py:1-482` (offline regex/heuristic), `decide/nemotron.py:1-60` (NVIDIA Nemotron 3.5 Decision 8B NVFP4, text-only, `/systemone`), `decide/structured.py:1-140` (JSON fallback on any provider), `decide/jev.py:1-124`, `decide/liquid.py:1-264`.
   - **Where it runs in `loop.py`:**
     - **Mid-stream stale-plan watch (`_replan_watch`, `loop.py:10717-10792`):** Polls `FrameRing` every 100 ms during a turn. Filters out small changes (`_small_change`), changes outside target windows (`_outside_target`), and already-churning regions like videos/tickers when the element table is unchanged (`_already_changing` + `_same_elements`, saving ~30% of frames on busy screens per `BENCHMARKS.md`). Only unexpected changes ask `needs_replan`; `p >= 0.6` interrupts the turn immediately.
     - **Overlapped `early_done` (`_run`, `loop.py:11941-12154`, `_early_done`, `loop.py:11282-11366`):** After a mutating turn, Freefall starts the **next planner turn** AND the `step_done` + `wait_questions` check (raced against deterministic `table_proof`) **in parallel** on the same frame, holding the new turn's command queue behind `self._hold` (`asyncio.Event`). If `early_done` proves the task finished, `turn_task` is cancelled before any command runs — saving an entire planner turn; if not finished, `self._hold.set()` releases lines that were already streaming in!
   - **Latency win / cost:** `README.md` cites 736 ms for 5 typed judgments on OpenAI Decisions API vs 2,619 ms TTFT on a planner. Overlapping `_early_done` with `_turn` hides the ~400 ms verification delay behind the next turn's TTFT when more steps are needed, and skips the next turn when done. Cost: extra decider calls (1–2 per step) and occasional cancelled speculative planner turns (`cancelled turns: 1.0` per task in `BENCHMARKS.md`).

6. **Event-driven settle (`ActOrWait`) & post-step checks**
   - **Code:** `brain/settle.py:1-579` (`StepPlan`, `LocalJudge`, `DecisionJudge`, `ActOrWait`), `brain/loop.py:10943-11055` (`_settle`, `_hold_until_after_ack`), `brain/done_plan.py:1-79`, `brain/done_recheck.py:1-109`, `brain/recover.py:1-235`.
   - **How it works:** Instead of a fixed post-action sleep, `ActOrWait.wait()` waits for the first changed frame after `client_t` (up to `react_s=1.5 s`). With `trust_first=True`, the **very first changed frame** is judged immediately by `LocalJudge` (checking `BUSY_ROLES`, small square spinners repeating 3x, recently opened windows `<0.35 s`, and ignoring caret/pre-existing churn boxes). If nothing is loading/animating, settle returns **immediately on the first changed frame** (0 ms extra quiet wait!). Only if `LocalJudge` or `DecisionJudge` says "wait" does it enforce `QUIET_S=0.3 s` up to `SETTLE_EXTRA_S=1.0 s`. `Recover` (`recover.py`) tracks no-progress streaks and blocks repeating dead actions while giving actionable reason-giving feedback (cutting repeated failed lines from 55% to 25% in Freefall's replay).
   - **Latency win / cost:** On typical clicks/typing, settle takes **~150 ms** (just the app's own render latency) instead of waiting a fixed quiet period. In `BENCHMARKS.md`, `app ms` is 154–155 ms median.

7. **Six per-action clocks + local JSONL telemetry**
   - **Code:** `clock.py:1-133` (`SessionClock`, `ActionTiming`, `CLOCKS`), `telemetry.py:1-103` (`Telemetry`).
   - **Clocks logged per action:** `observation` (`frame_t -> request_t`), `transport` (`request_t -> headers_t`), `inference` (`headers_t -> line_start_t`), `line` (`line_start_t -> line_done_t`), `dispatch` (`line_done_t -> dispatched_t`), `app_response` (`dispatched_t -> app_response_t`), `feedback` (`app_response_t -> next request_t`). Scrubs secrets/typed values (`typed_text.scrub`), never stores screenshots on disk.
   - **Latency win / cost:** Negligible overhead (<0.5 ms per event); essential for spotting whether a slowdown is capture, tunnel, prefill, generation, settle, or safety.

8. **Optional pointer lane (`point/dexter.py`) and Live mode (`live/agent.py`)**
   - **Code:** `point/dexter.py:1-488` (`DexterPointer`), `live/agent.py:1-1249`.
   - **How they work:** `DexterPointer` connects over WebSocket to a 0.8B continuous-control model (`Dexter-1`) at `control_hz`, streaming cropped JPEG frames with a drawn virtual cursor and turning action rows into standard Freefall lines that still pass `SafetyGate`. `Live` mode connects Gemini Live / OpenAI Realtime with 6 tools (`act`, `find`, `check`, `say`, `draw`, `task`) and streams ~1 fps + mic PCM.
   - **Relevance to Skydive:** Both are low-priority for today (see Section 3, items 8–9): Skydive's DOM element IDs already solve precise browser clicking without a separate 0.8B pointer server, and Skydive's brain is local Holo4 on a Colab L4 rather than a hosted Gemini Live/OpenAI Realtime API.

---

## 2. Skydive's Loop Today: Where the Time Goes per Step

Skydive's current loop is strictly **synchronous, single-action, pull-based, and heavily padded with redundant screenshots and waits**.

Tracing one complete turn (`observe -> model -> act -> settle -> next observe`):

1. **Hub asks laptop for a full fresh observation (`brain.py:514-515` -> `api.py:92-96` -> `hands/daemon.py:953-1010`)**
   - Hub sends `observe` over the `trycloudflare` WSS tunnel (1/2 RTT).
   - `AgentBrowser.observe()` (`hands/browser.py:1600-1677`) runs **sequentially**:
     - `self.tabs()` (`browser.py:1609`) -> CDP `Target.getTargets`.
     - `observer.js:observe(150)` (`browser.py:1624`, `observer.js:445-580`) -> walks the entire DOM, open shadow roots, and same-origin iframes, calling `getComputedStyle()` on every element and sorting in reading order.
     - `_eval_json` for `location.href`, `document.title`, `window.innerWidth/Height` (`browser.py:1636-1641`) — a separate CDP round-trip even though `observer.js` already ran in the page.
     - `_capture_screenshot()` (`browser.py:1656`, `2833-2854`): hides cursor overlay (`_cursor_hide`, another CDP `Runtime.evaluate`), calls CDP `Page.captureScreenshot(jpeg, q=70)`, and in `window` mode runs `_fit_jpeg_b64()` (`browser.py:42-63`: base64 decode -> Pillow JPEG decode -> bilinear resize -> JPEG re-encode -> base64 encode).
   - `daemon.py:1009` seals the full JSON frame (including base64 JPEG, typically 60–250 KB) with `canonical()` + HMAC-SHA256 (`protocol.py:157-169`) and sends it back over `trycloudflare` WSS (2/2 RTT).
   - Note: `daemon.py:1001-1006` also base64-decodes the screenshot a second time on the laptop for `_last_screenshot`, and `brain.py:529` (`keep_shot`) base64-decodes it again on the hub.

2. **Hub builds prompt and makes a blocking, non-streaming LLM call (`brain.py:530-544`, `ModelClient.chat` at `brain.py:103-147`)**
   - `ModelClient.chat()` sends `"stream": False`, `"parallel_tool_calls": False`, `"tool_choice": "required"`, `"max_tokens": 3072` (`brain.py:104-107`).
   - It creates a **brand new `aiohttp.ClientSession()` on every single call** (`brain.py:116`), paying connection setup overhead every turn (small on loopback, avoidable).
   - Even if Holo4 emits multiple tool calls, `brain.py:25` hardcodes `MAX_CALLS_PER_REPLY = 1` and skips calls 2..N (`brain.py:567-569`).
   - Because `stream: False`, the hub blocks until the **entire** generation (including all reasoning tokens if `think="on"` and full JSON tool-call arguments) completes.
   - Baseline measurements from `docs/SKYDIVE.md` §11 (recorded on 2x T4; current L4 numbers are being measured by Astra — see Section 6):
     - **Holo4-35B-A3B Q4_K_M (thinking off):** 2.8 s on 2x T4 (observed 2.5–7.5 s across pages depending on DOM element list size / cache hits); 576–604 tok/s prefill, 72–77 tok/s decode. On a single 24 GB L4 (`sm_89`), 19.8 GiB weights + ~0.86 GiB mmproj nearly fill VRAM (requiring tight KV cache / `-ctk q8_0 -ctv q8_0`), while Ada Tensor Cores should speed up vision/prompt prefill.
     - **Holo4-27B Q4_K_M (15.7 GiB + 0.86 GiB mmproj):** 9.3 s (thinking off), ~12–20 s (thinking on) on 2x T4; ~13.5 tok/s decode. On L4, ~3–4 GiB VRAM remains free and prefill is much faster, though decode stays bandwidth-bound (~300 GB/s on L4).
     - **Holo-3.1-9B Q8_0 (8.9 GiB) / Q4_K_M (~5.5 GiB):** leaves 10–14 GiB free on L4 and decodes much faster, at lower complex-task accuracy.

3. **Hub sends 1 `act` over tunnel; laptop enforces gap, resolves twice, animates, takes 2 MORE screenshots, and waits to settle**
   - Hub sends `act` over `trycloudflare` WSS (`brain.py:596`, `api.py:98-103`).
   - `daemon.py:_execute_act_locked()` (`daemon.py:1066-1431`):
     - Checks `obs_id` freshness and sets `latest.used = True` (`daemon.py:1146`), strictly enforcing **1 action per observation**.
     - **Resolve #1 (`daemon.py:1149`):** `browser.resolve(action)` (`browser.py:1679-1722`) calls `self.tabs()` (`Target.getTargets`) + `observer.js` (`describe`/`elementAt`/`activeElement`) for `policy.classify()`.
     - **Pace gap wait (`daemon.py:1340`, `_wait_action_gap` at `1027-1064`):** sleeps until `min_action_gap_s = 1.2 s` (`config.py:42`) has elapsed since the previous action ended. Today this is mostly masked when the model takes >2.5 s, **but the instant we stream multiple actions per turn or speed up the model, this 1.2 s floor becomes a massive hard brake!**
     - **Pre-action snapshot + Screenshot #2 (`browser.py:1735`, `_snapshot_state` at `2878-2910`):** runs `_eval_json` + `mutationCount()` + **`_pixel_hash()` (`browser.py:2856-2876`)**, which calls `_cursor_hide()` and a full **`Page.captureScreenshot(jpeg, q=30)`**!
     - **Window-mode animation overhead (`browser.py:72-74`):**
       - `_cursor_move` waits `CURSOR_MOVE_WAIT_S = 0.20 s` (`browser.py:2803-2804`) before every click/hover/type/scroll/drag.
       - `_type_visible` (`browser.py:2765-2790`) types 1 char per `TYPE_CHAR_DELAY_S = 0.028 s` AND runs a CDP `_check_typing_target_focused()` `Runtime.evaluate` **before every single character**! A 30-character string takes **~0.9–1.2 s** just to animate (capped around 80 chunks / ~2.5 s).
     - **Resolve #2 (`browser.py:1789-1850`, `_resolve_pointer_target`):** runs `_check_stale_viewport()` + `describe()` + `scrollIntoViewIfNeeded()` + `elementAt()` — duplicating work from Resolve #1.
     - **Post-action load + settle wait (`browser.py:1767-1774`, `_wait_for_settle` at `2576-2633`):**
       - `_wait_load_or_dialog` adds an unconditional `await asyncio.sleep(0.12)` (`browser.py:2547`).
       - `_wait_for_settle` polls `observer.mutationCount()` every `50 ms` via CDP `Runtime.evaluate` until mutations stay unchanged for **`DEFAULT_SETTLE_QUIET_S = 0.6 s`** (`config.py:40`), capped at **`DEFAULT_SETTLE_CAP_S = 4.0 s`** (`config.py:41`).
       - **Critical flaw:** even on an instant static click, `_wait_for_settle` **always burns at least 600 ms** waiting for quiet! And on any modern site with a live clock, video player, ad ticker, or blinking DOM spinner, `mutationCount()` never stops changing, so **every single action burns the full 4,000 ms cap**!
     - **Post-action snapshot + Screenshot #3 (`browser.py:1785`, `_diff_state` -> `_snapshot_state` at `2912-2936`):** runs `_eval_json` + `mutationCount()` + **`_pixel_hash()` (`Page.captureScreenshot` #3!)**.
   - Laptop sends `result` (WITHOUT the fresh screenshot or element list!) back over `trycloudflare` WSS (`daemon.py:1441-1452`), forcing the hub to immediately pay **another** tunnel RTT + **Screenshot #4** (`observe`) on the very next loop iteration!

### 2.1 Per-step latency budget today

| Stage | Skydive `file:line` | Typical cost per step today | Worst-case / hidden trap |
|---|---|---|---|
| `observe` tunnel RTT + HMAC | `api.py:92-96`, `link.py:553`, `protocol.py:157` | ~80–250 ms (cloudflared) | Spikes on large base64 JPEG (>200 KB) |
| DOM `observer.js` + `tabs()` + `_eval_json` | `browser.py:1609-1645`, `observer.js:445-580` | ~30–120 ms | Heavy SPAs with deep shadow DOM |
| Screenshot #1 (`observe`) + `_fit_jpeg_b64` | `browser.py:2833-2854`, `42-63` | ~50–180 ms (headless ~50 ms; HiDPI window + Pillow ~150 ms) | Minimised window: 3,000 ms timeout |
| Model inference (blocking `stream: False`) | `brain.py:103-147` | **2,500–7,500 ms** (35B-A3B think off); **9,300–20,000 ms** (27B) | Wait for entire output before 1st action; 1 action/turn max |
| `act` tunnel RTT + Resolve #1 + `policy.classify` | `daemon.py:1149-1159`, `policy.py:1049` | ~80–200 ms (`policy.py` itself <1 ms) | Extra `Target.getTargets` in `resolve` |
| Pace gap (`min_action_gap_s`) | `daemon.py:1027-1064`, `config.py:42` | 0 ms when model >1.2 s; **up to 1,200 ms** on fast/chained actions | Hard ceiling of 0.83 actions/s |
| Pre-act `_snapshot_state` (Screenshot #2) | `browser.py:1735`, `2856-2910` | ~40–120 ms | Redundant: `observe` just captured the page |
| Window-mode animations (`_cursor_move`, `_type_visible`) | `browser.py:2765-2805` | 0 ms (headless); **200 ms/click + 28 ms/char** (window) | Typing 60 chars = **~1.7–2.2 s** + 60 CDP evals |
| Resolve #2 + CDP Input dispatch | `browser.py:1789-2150` | ~20–60 ms | Duplicates Resolve #1 |
| Post-act `_wait_for_settle` | `browser.py:2576-2633`, `config.py:40-41` | **>=600 ms** (quiet floor) | **4,000 ms** on any page with ticking DOM mutations |
| Post-act `_diff_state` (Screenshot #3) | `browser.py:1785`, `2856-2936` | ~40–120 ms | Immediately discarded; hub asks for Screenshot #1 again! |
| **Non-model overhead per step** | — | **~1.0–1.8 s (headless), ~1.5–3.5 s (window)** | **~5.0–6.0 s** on animated/live pages |
| **Total wall time per action (35B-A3B think off)** | — | **~3.8–9.0 s per single action** | **~12–25 s** for a 3-action form step (click + type + Enter) |

**Key takeaway:** Today, a simple 3-action browser sequence (focus search box -> type query -> click Search) takes **3 full turns, 9–12 CDP screenshots, 6 tunnel RTTs, 3 settle waits, and 3 LLM calls (~12–25 s)**. With Freefall's loop adapted to Skydive, that same sequence becomes **1 LLM call (streaming), 1–2 frames, 0 redundant pixel-hash screenshots, reactive settle, and ~3–4 s total** — and simple user commands like "scroll down" or "reload" drop from **~4 s to <25 ms**.

---

## 3. Ranked Port List

Ranked by **(latency or smoothness win) ÷ (effort and risk)**. Every item preserves Skydive's laptop trust boundary ("models propose, code decides").

---

### Rank 1: Reactive settle + eliminate redundant screenshots & pace-gap bottleneck on Hands
**Ratio:** Huge win (**-0.8 s to -4.5 s per step**, eliminates 2/3 of screenshots and 4 s animated-page stalls) ÷ very low effort, very low risk.

- **Freefall mechanism:**
  - `brain/settle.py:249-310, 507-579` (`ActOrWait`, `trust_first=True`: return on the first real reaction instead of waiting a fixed quiet window; ignore pre-existing DOM/pixel churn).
  - `capture/gate.py:70-139` (reuse existing screenshot/frame for diff instead of capturing separate before/after pixel-hash screenshots).
- **Exact Skydive files & functions to change:**
  - `sabha/skydive/hands/browser.py`:
    - `_wait_for_settle()` (`browser.py:2576-2633`): record pre-action mutation baseline and **churn rate** (if mutations were already firing before the action, do not wait for total DOM silence); switch from unconditional `settle_quiet_s=0.6` to reactive settle: wait up to `0.5 s` for first DOM/navigation/dialog reaction, then `0.15–0.25 s` quiet only if mutations are still bursting, capped at `1.5 s` (configurable via `config.json`). Keep longer `NAV_LOAD_TIMEOUT_S` only when `nav_started_event` fired.
    - `_snapshot_state()` / `_diff_state()` / `_pixel_hash()` (`browser.py:2856-2936`): **remove the pre-act `_pixel_hash()` CDP screenshot** (reuse the hash of `tab.last_obs["shot"]["b64"]` which was just captured!). On post-act, if `url`, `title`, `dom`, `dialog`, or `new_tab` already changed, skip the low-quality `_pixel_hash` screenshot — or better yet, combine with Rank 3/4 so the post-act capture IS the next observation!
    - `_do_type()` / `_type_visible()` (`browser.py:2092-2110`, `2765-2790`): make animated char-by-char typing optional (`fast_type: true` default, or batch into 8–12 char chunks at 15 ms with focus check per chunk instead of per char) and cut `CURSOR_MOVE_WAIT_S` from `0.20 s` to `0.06–0.08 s` (still smooth CSS transition, 3x faster).
    - `resolve()` / `_resolve_pointer_target()` (`browser.py:1679-1722`, `1789-1850`): pass the resolved snapshot from `daemon.py` into `browser.act()` (or skip redundant `self.tabs()` when `resolve` is called right before `act` with no approval wait).
  - `sabha/skydive/hands/config.py`:
    - Lower defaults (`DEFAULT_SETTLE_QUIET_S = 0.2`, `DEFAULT_SETTLE_CAP_S = 1.5`, `DEFAULT_MIN_ACTION_GAP_S = 0.15` for same-turn/fast actions, keeping configurable override for users who want slow demo pacing).
  - `sabha/skydive/hands/daemon.py`:
    - `_wait_action_gap()` (`daemon.py:1027-1064`): honor the smaller gap and skip the gap completely between chained steps of a single streamed turn (e.g., `click` -> `type` -> `press Enter`), applying any cooldown only across turns if configured.
- **Protocol changes (`docs/SKYDIVE.md`, `protocol.py`):**
  - `protocol.py`: none.
  - `docs/SKYDIVE.md` §6 ("Pace and scroll cap"): document the new reactive settle defaults (`0.2 s` quiet / `1.5 s` cap, churn-aware) and reduced `min_action_gap_s`.
- **How to test:**
  - Unit tests in `tests/test_skydive_browser.py`: (1) static page click settles in <250 ms (not 600+ ms); (2) page with a `setInterval` ticking DOM counter every 100 ms does NOT stall for 4.0 s; (3) `Page.captureScreenshot` call count per `observe + act` drops from 3 to 1 (or 2 when DOM didn't change).
  - Existing headless Chrome form/dialog/navigation tests must still pass 100% (verify no flaky post-click reads).

---

### Rank 2: Instant command grammar on the hands side (0 model calls, ~10–25 ms)
**Ratio:** Massive UX & latency win (**~4,000 ms -> ~15 ms**, works even while the Colab L4 box is loading or disconnected) ÷ low effort, very low risk.

- **Freefall mechanism:**
  - `instant.py:1-719` (`match`, `button_name`, `named_control`, `plan`) and `server/session.py:2486-2580` (`run_instant`).
- **Exact Skydive files & functions to change:**
  - **New file `sabha/skydive/hands/instant.py`** (adapted from Freefall's `instant.py` with MIT attribution, tailored strictly to Chrome/Skydive's action vocabulary):
    - `match(text: str, *, last_scroll, now, elements, tabs) -> dict | None`: returns a standard Skydive action dict (from `docs/SKYDIVE.md` §4) or `None` to fall through to the hub/model:
      - `scroll up/down [N | a bit | a lot | [half] a page]` / `page up|down` -> `{"kind": "scroll", "direction": ..., "amount": ...}`
      - `again` / `a little more` / `more` (within 15 s of a scroll) -> scaled repeat of last scroll
      - `back` / `go back`, `forward` / `go forward`, `reload` / `refresh` -> `{"kind": "back"|"forward"|"reload"}`
      - `new tab [url]` / `open <domain or https://...>` -> `{"kind": "new_tab"|"navigate", "url": ...}` (using Freefall's bare-domain TLD check from `open_links.py`)
      - `next tab` / `previous tab` / `close tab` -> `{"kind": "switch_tab"|"close_tab", "tab": ...}` computed from current `tabs` list
      - `zoom in` / `zoom out` -> `{"kind": "press", "keys": "Control+="|"Control+-"}`
      - `press <key chord>` -> `{"kind": "press", "keys": ...}` (validated against `hands/keys.py`)
      - `type "<text>"` / unquoted non-tasky `type hello` -> `{"kind": "type", "text": ...}`
      - `click <name>` / `press <name>` -> exact unique case-insensitive match against `tab.last_obs["elements"]` (pressable roles only, non-disabled, non-password) -> `{"kind": "click", "id": el["id"], ...}`
    - Strict `_TASKY` guard (`and`, `then`, `into`, `for`, `about`, commas, etc.) so multi-step or ambiguous requests always go to Holo4.
  - `sabha/skydive/hands/daemon.py`:
    - `submit_user_task()` (`daemon.py:678-689`) and `send_user_message()` (`daemon.py:691-697`): when no hub task is actively executing a step (or for standalone console inputs), run `instant.match(...)` first.
    - New helper `_run_instant(text: str, action: dict)` inside `HandsDaemon`: acquires `_act_lock`, ensures browser is up, runs `browser.resolve(action)` + **`policy.classify(action, resolved, instant_ctx)`** + full local approval flow if `ask` + `browser.act(action)` + `actions.jsonl` logging + refreshes live screenshot for console. If STOP is active, refuses immediately (`STOP is active`).
    - If connected to hub, sends a lightweight informational event `{"t": "instant.done", "text": text, "action": safe_action, "result": res}` (optional, ignored by older hubs) so Sabha UI logs stay in sync.
  - `sabha/skydive/hands/console.py`:
    - `_api_tasks()` (`console.py:293-302`): handle immediate local completion return (`{"ok": True, "instant": True, "result": ...}`) — allowing instant commands even when the hub link is disconnected!
- **Protocol changes (`docs/SKYDIVE.md`, `protocol.py`):**
  - `protocol.py`: none (reuses existing sealed channel).
  - `docs/SKYDIVE.md` §3.4 & §6: document the optional informational `hands -> hub` `instant.done` frame and list the supported instant grammar phrases on the laptop hands.
- **How to test:**
  - New `tests/test_skydive_instant.py`: table of 50+ match/non-match cases (verifying `"scroll down"`, `"again"`, `"reload"`, `"open example.com"`, `"click Search"` match; `"scroll down and click buy"`, `"type a reply to Bob"` return `None`).
  - Safety tests: verify `"click Send"` / `"open http://127.0.0.1"` / `"open http://evil.com/app.exe"` via instant grammar STILL trigger `policy.py` approval or hard block, and STOP blocks instant commands.
  - Latency test against headless Chrome: assert `"scroll down"` completes in <100 ms with hub disconnected (`link=None`).

---

### Rank 3 (Port Item (a)): Streaming line-by-line dispatch from `llama-server` SSE + multi-action turns
**Ratio:** Highest end-to-end model-speedup win (**cuts multi-step tasks by 2–3x** by collapsing turns + running action 1 while action 2 streams) ÷ moderate effort, moderate risk.

- **Freefall mechanism:**
  - `providers/_http.py:258-340` (`sse_json` with pooled connection + background `finish_later`), `providers/openai_compatible.py:92-135`, `brain/stream_guard.py:32-127`, `commands.py:931-1042` (`LineParser`), `brain/loop.py:8930-9162` (streaming producer + ordered `dispatcher()` consumer).
- **Critical design choice for Holo4 — two compatible formats:**
  Holo4 (`Hcompany/Holo4-27B` / `Holo4-35B-A3B`) was trained for OpenAI-style JSON tool calling on `[0, 1000]` coordinates (`docs/SKYDIVE.md` §2). Switching abruptly to a custom line grammar without verifying Holo4's zero-shot compliance carries accuracy risk. Therefore, Skydive should implement a **unified streaming dispatcher** supporting two parser front-ends selectable via `SKYDIVE_WIRE_FORMAT=lines|tools`:
  1. **`lines` mode (Freefall-style command-per-line, preferred if Astra confirms Holo4 compliance):**
     - Prompt omits the 20 JSON tool schemas (saving **~900–1,200 prompt tokens** and speeding up TTFT!) and defines a terse browser line grammar using `[0, 1000]` coords or `#id`:
       ```text
       click #12 [right|double]        | click X Y [right|double]
       type #12 "text" [clear] [submit]| type "text" [clear] [submit]
       press Control+A                 | scroll down 0.8 [X Y]
       hover #12                       | drag X1 Y1 X2 Y2
       select #12 "Option"             | navigate "https://..."
       back | forward | reload         | new_tab "https://..."
       switch_tab T2 | close_tab T2    | dialog accept ["text"]
       wait 1.0 ["until text"]         | ask "question"
       answer "summary"
       ```
     - `LineParser` parses each completed line on `\n` (skipping `<think>...</think>` blocks if `reasoning_content` leaks into `content`) and converts it straight into the existing Skydive action dict (`sabha/skydive/actions.py`).
     - Because lines are 4–10 tokens each (at 75 tok/s on 35B-A3B, **~60–130 ms per line**), action 1 dispatches immediately while action 2 is still generating.
  2. **`tools` mode (streaming incremental tool-call parser, zero prompt-regression fallback):**
     - Sends `"stream": True`, `"parallel_tool_calls": True` to `llama-server`.
     - Accumulates `choices[0].delta.tool_calls[idx]` chunks as SSE events arrive. The moment `idx` advances to `idx + 1` (or `finish_reason == "tool_calls"`), tool call `idx` is complete -> validate via `actions.parse_call()` -> push onto the dispatcher queue immediately while tool call `idx + 1` is still streaming!
     - Works out-of-the-box with Holo4's native tool-calling training and already lets Holo4 chain e.g. `type` + `click` or `click` + `press` in one streamed turn.
- **Exact Skydive files & functions to change:**
  - `sabha/skydive/brain.py`:
    - `ModelClient` (`brain.py:77-147`):
      - Hold a persistent pooled `aiohttp.ClientSession` (reused across turns, closed in `SkydiveManager.close()`) instead of creating a new session per call.
      - Add `async def chat_stream(self, messages, tools=None) -> AsyncIterator[StreamEvent]` reading `llama-server` SSE (`data: {...}\n\n`, stopping at `data: [DONE]`), yielding `HeadersEvent` (for `transport` clock), `ReasoningDelta`, `TextDelta`, `ToolCallComplete`, and `UsageEvent`. Explicitly close the HTTP response on task cancel/STOP so `llama-server` aborts slot generation immediately!
    - `SkydiveManager._run()` (`brain.py:482-632`):
      - Lift `MAX_CALLS_PER_REPLY` from `1` to `6` (`SKYDIVE_MAX_CALLS_PER_TURN`, default `6`, matching Freefall's prompt guidance).
      - Run a **producer (SSE stream + `LineParser`/`ToolCallAssembler` + `StreamGuard`)** concurrently with an **ordered `dispatcher()` coroutine** consuming an `asyncio.Queue` of parsed actions.
      - **Chain-break rules inside `dispatcher()`:** if any dispatched action returns `status != "done"` (`blocked`, `denied`, `failed`, `stopped`), or `changed.url`, `changed.new_tab`, or `changed.dialog` is true, set `plan_broken = True`, cancel the SSE stream immediately (`aclose()`), skip any remaining queued lines, and tell the model which lines ran and which were skipped.
      - If `user.message` arrives in `task.inbox` mid-stream, cancel the SSE stream and drain/abort remaining queued actions.
  - `sabha/skydive/actions.py` (or new `sabha/skydive/line_parser.py`):
    - Port `StreamGuard` (`freefall/brain/stream_guard.py`) and `LineParser` (`freefall/commands.py:931-1042`) mapping browser lines -> existing Skydive action dicts (`_action()`).
  - `sabha/skydive/prompt.py`:
    - Add `LINES_SYSTEM_PROMPT` (for `SKYDIVE_WIRE_FORMAT=lines`) instructing Holo4 to emit 1–6 confident commands per line and stop after navigation/page-changing clicks. Keep `SYSTEM_PROMPT` updated for `parallel_tool_calls: True` when in `tools` mode.
  - `sabha/skydive/hands/daemon.py`:
    - `_execute_act_locked()` (`daemon.py:1132-1146`): relax the strict one-act-per-`obs_id` rule to support **turn chains** safely:
      - Track `latest.chain_seq` (starts at 0) on `_LatestObs`.
      - Allow `act` with `"chain_seq": k` (`k == latest.chain_seq`) for the same `obs_id` up to `MAX_CHAIN = 6`, **ONLY IF** the previous action in that chain succeeded (`status == "done"`) AND did **not** trigger a navigation (`changed.url`), new tab (`changed.new_tab`), dialog (`changed.dialog`), or viewport resize. Any such change sets `latest.used = True`, so any subsequent chained `act` from the same turn is rejected with `"stale observation"`.
      - Keep `latest.used = True` after 1 action whenever `chain_seq` is omitted (100% backwards-compatible with v1 hubs!).
- **Protocol changes (`docs/SKYDIVE.md`, `protocol.py`):**
  - `protocol.py`: none (no wire-level framing change).
  - `docs/SKYDIVE.md` §3.4 & §7: add optional `"chain_seq": int` (0-indexed within one turn's `obs_id`, max 5) to `act`; specify that hands invalidate the chain immediately on navigation, dialog, new tab, failure, block, denial, or viewport resize; update `docs/SKYDIVE.md` §7 to document streaming SSE dispatch and `SKYDIVE_WIRE_FORMAT`.
- **How to test:**
  - Unit tests for `LineParser` + `StreamGuard` (normal lines, `<think>` blocks, cut-off lines at `max_tokens`, malformed lines aborting tail, `0-1000` coordinate conversion).
  - Unit tests for `ModelClient.chat_stream` against a local mock aiohttp SSE server simulating chunked delays between lines 1 and 2, asserting line 1's `hands.act()` is called **before** line 2 finishes streaming.
  - End-to-end headless Chrome test: scripted streaming fake model emits `type #1 "Alice"` then `click #2` (Search) in one turn -> verify both execute under one `obs_id` (`chain_seq` 0, 1); test chain-break when line 1 navigates or triggers an approval denial (line 2 must NOT run!).

---

### Rank 4 (Port Item (d)): Continuous, change-gated observation over CDP (`Page.startScreencast` + piggybacked/pushed obs)
**Ratio:** High latency & smoothness win (**eliminates 1 full tunnel RTT per step, eliminates all manual `Page.captureScreenshot` stalls, gives live smooth console preview + mid-stream change detection**) ÷ moderate effort, moderate risk.

- **Freefall mechanism:**
  - `capture/gate.py:70-139` (`ChangeGate`), `capture/ring.py:19-223` (`FrameRing`, `wait_change_after`, `shows_after`), `server/session.py:891-973`.
- **How to adapt cleanly to Chrome CDP + cloudflared tunnel:**
  Unlike Freefall's local macOS ScreenCaptureKit, Skydive has **CDP inside Chrome** and a **WAN tunnel (`trycloudflare`)** between the laptop and the Colab L4 box:
  1. **Laptop-side continuous screencast (`Page.startScreencast`):**
     - Enable `Page.startScreencast(format="jpeg", quality=70, maxWidth=vw, maxHeight=vh, everyNthFrame=1)` on the active agent tab whenever a task is granted (and stop it when idle to save laptop CPU!).
     - Chrome's compositor pushes `Page.screencastFrame` **only when pixels actually paint**, already scaled to CSS viewport `vw x vh` (no Pillow resize needed in window mode!). Immediately reply `Page.screencastFrameAck(sessionId)` to keep frames flowing.
     - Run Freefall's `ChangeGate` (`capture/gate.py`, ported to `sabha/skydive/hands/frame_ring.py`) on incoming screencast frames to compute `changed`, `changed_rect`, and filter caret blinks, storing the last 8 frames with monotonic `captured` timestamps in a laptop-side `FrameRing`.
     - **Immediate local wins:**
       - Console `/api/live.jpg` serves directly from `FrameRing.newest()` (live smooth preview without polling!).
       - Post-action pixel-change detection in `browser.act()` simply reads `FrameRing.wait_change_after(posted_t)` — **zero `Page.captureScreenshot` calls needed** (fallback to `Page.captureScreenshot` only if screencast has no frame yet, e.g., right after tab creation or if a JS dialog froze the compositor).
  2. **DOM mutation push from `observer.js`:**
     - Register a CDP `Runtime.addBinding(name="__skydiveEvent")` per tab. Inside `observer.js`'s existing `MutationObserver` (`observer.js:46-75`), debounce by ~80 ms and emit lightweight `{type: "dom_dirty", mutations, url}` signals to Python instead of polling `mutationCount()` every 50 ms via `Runtime.evaluate`!
  3. **Tunnel-friendly observation delivery (piggybacked `obs` + change-gated `obs.push`):**
     - Do **not** flood raw 10 fps JPEGs over `trycloudflare` WSS (bandwidth + HMAC overhead).
     - Instead:
       - **Piggyback fresh `obs` on `result` (or immediately push `obs.push` right after `act` settles):** once `browser.act()` finishes settling, the hands already have the newest frame in `FrameRing` and can immediately extract the DOM element list and push `{"t": "obs.push", "task": tid, "obs_id": ..., ...}` (or attach it inside `result["next_obs"]`). That eliminates the hub's `observe` request RTT completely (**saves 1 full tunnel RTT every single step**)!
       - **Mid-turn unexpected change push (`obs.event`):** while a task is running and no `act` is executing (i.e., while Holo4 is thinking/streaming), if `Page.frameNavigated`, `Page.javascriptDialogOpening`, `Target.targetCreated`, or a large `FrameRing` `changed_rect` outside pre-existing churn occurs >1.0 s after the last action, push `{"t": "obs.event", "task": tid, "reason": "navigated|dialog|pixels", "obs": ...}` so the hub can interrupt a stale streaming turn (Freefall's `_replan_watch`)!
       - Keep explicit `observe` request/response working as the initial/fallback pull path (100% backwards-compatible).
- **Exact Skydive files & functions to change:**
  - **New file `sabha/skydive/hands/frame_ring.py`**: port `ChangeGate` + `FrameRing` + `shows_after` from `freefall/capture/gate.py` & `ring.py` (with graceful pure-bytes equality fallback if Pillow is not installed).
  - `sabha/skydive/hands/browser.py`:
    - Start/stop `Page.startScreencast` on active tab (`_start_screencast`, `_stop_screencast`, `_on_screencast_frame`), feeding `FrameRing`.
    - Register `Runtime.addBinding("__skydiveEvent")` in `_configure_tab()` (`browser.py:1302-1350`) and handle `Runtime.bindingCalled` to wake `_wait_for_settle()` immediately without 50 ms polling!
    - Update `observe()` (`browser.py:1600-1677`) to grab the latest frame from `FrameRing` if captured after the last action (fallback to `Page.captureScreenshot` if older or missing).
  - `sabha/skydive/hands/observer.js`:
    - In `attachMutationObserver` (`observer.js:46-75`), call `window.__skydiveEvent` (debounced ~80 ms) when mutations occur.
    - Also return `url`, `title`, `w`, `h` inside `observe()` (`observer.js:567-579`) to delete the redundant `_eval_json` call in `browser.py:1636-1641`!
  - `sabha/skydive/hands/daemon.py`:
    - Start screencast on `task.grant`, stop on `task.end`/STOP.
    - After `browser.act()` settles, optionally build `next_obs` immediately and include it in `result` (when hub declares `"push_obs": true` capability) and push `obs.event` on unexpected mid-turn navigation/dialog.
  - `sabha/skydive/api.py` & `sabha/skydive/brain.py`:
    - Accept `obs.push` / `obs.event` in `Link._dispatch()` (`api.py:249-290`), store in a hub-side `FrameRing` / latest-obs slot, and allow `brain.py:_run()` to consume `res["next_obs"]` directly without sending a separate `hands.observe()` round-trip.
- **Protocol changes (`docs/SKYDIVE.md`, `protocol.py`):**
  - `protocol.py`: none (text JSON frames up to 8 MiB already suffice; note `MAX_FRAME` stays 8 MiB).
  - `docs/SKYDIVE.md` §3.4:
    - Add optional `"next_obs": {...}` field on `result` (same schema as `obs`, with a fresh `obs_id` registered in `_latest_obs`).
    - Add `hands -> hub` unsolicited frames `obs.push` (fresh observation for active task) and `obs.event` (unexpected navigation/dialog/screen change mid-turn).
    - Advertise `"screencast": true, "push_obs": true` in `caps` (`hello` / `status`).
- **How to test:**
  - Unit tests for `frame_ring.py`: identical frame skipped, caret blink (`<=4x48`) ignored, broad change emits `changed_rect`, `shows_after` rejects pre-action frames.
  - Headless Chrome test: verify `Page.startScreencast` populates `FrameRing`, `observe()` uses cached screencast frame with 0 `Page.captureScreenshot` calls, and a mid-turn `window.location` change emits `obs.event`.
  - Tunnel/link test: verify `result` with `next_obs` lets `SkydiveManager._run()` run a 3-step task with only **1** `observe` request instead of 3.

---

### Rank 5 (Port Item (e)): Per-step six clocks & JSONL telemetry
**Ratio:** High engineering leverage (makes every optimization measurable, exposes real vs perceived latency on laptop + tunnel + box) ÷ very low effort, zero risk.

- **Freefall mechanism:**
  - `clock.py:1-133` (`SessionClock`, `ActionTiming`, 6 clocks + `line_ms` + table formatter) and `telemetry.py:1-103` (`Telemetry` JSONL writer with secret scrubbing).
- **Exact Skydive files & functions to change:**
  - **New file `sabha/skydive/clock.py`** (shared by hub & hands, stdlib only):
    - Port `SessionClock` and `ActionTiming` adapted to Skydive's split hub/laptop architecture:
      - `observation_ms`: frame captured (or `observe` sent) -> model request sent (split into `obs_rtt_ms` + `capture_ms` when reported by hands).
      - `transport_ms`: model request sent -> HTTP response headers received from `llama-server`.
      - `inference_ms`: headers received -> first token of this action's line/tool call (TTFT for action 1).
      - `line_ms`: first token of action -> complete action parsed.
      - `dispatch_ms`: action parsed -> `act` sent over tunnel + laptop `resolve` + `policy` + CDP input posted (with `hands_dispatch_ms` and `tunnel_rtt_ms` breakdown).
      - `app_response_ms`: input posted -> first changed frame / DOM reaction (plus `settle_ms` and `gap_ms`).
      - `feedback_ms`: post-action observation ready -> next model request sent.
  - `sabha/skydive/brain.py`:
    - Record `ActionTiming` per action in `_run()`, include `"clocks": timing.clocks()` in `skydive.action` / `skydive.step` events (`brain.py:553, 610`), and append to a per-task local JSONL telemetry file (`<hub_data_dir>/skydive/runs/<task_id>.jsonl`), scrubbing password/secret fields and never writing base64 screenshots.
  - `sabha/skydive/hands/browser.py` & `daemon.py`:
    - Measure `observe_ms` (`dom_ms`, `shot_ms`), `resolve_ms`, `gap_ms`, `input_ms`, `settle_ms`, `diff_ms`, and `posted_mono` on the hands side; log them in `actions.jsonl` (`daemon.py:1416-1430`) and return a compact `"timing": {...}` dict on `obs` and `result`.
  - `sabha/skydive/hands/__main__.py`:
    - Add a `python -m sabha.skydive.hands replay [log_path]` subcommand printing Freefall's `timing_header()` / `table_row()` summary (`obs | net | inf | line | disp | app | fb | total`).
- **Protocol changes (`docs/SKYDIVE.md`, `protocol.py`):**
  - `protocol.py`: none.
  - `docs/SKYDIVE.md` §3.4 & §5.5: add optional `"timing"` dict (`capture_ms`, `dom_ms`, `shot_ms` on `obs`; `resolve_ms`, `gap_ms`, `input_ms`, `settle_ms`, `approval_ms` on `result`) and document the six-clock schema.
- **How to test:**
  - Unit tests verifying all 6 clocks are finite non-negative numbers on a mocked end-to-end task, `replay` formats cleanly, and no password/token text or screenshot bytes appear in the JSONL output.

---

### Rank 6 (Port Item (f)): Keeping safety intact under streaming, chaining, and instant commands
**Ratio:** Mandatory invariant (non-negotiable safety preservation; zero regression on "models propose, code decides") ÷ low effort, must be built alongside Ranks 2–4.

- **Freefall mechanism:**
  - `safety/gate.py:4245-6450` (hard rules + name floors never overridden by scores; ordered `finalize()` even when assessments run concurrently), `brain/loop.py:7385-7420` (aborting queued commands on stop/refusal/screen move), `server/dispatch.py:114-137` (`stale()` check right before sending), `safety/killswitch.py`.
- **Exact Skydive invariants & files to verify/update:**
  1. **Laptop remains the sole trust boundary (`docs/SKYDIVE.md` §1 rule 4):**
     - `sabha/skydive/hands/policy.py`: untouched hard blocks (`url_allowed`, Google account/Gmail blocks, executable downloads, private/loopback IP blocks, action/time/repeat limits) and `ask` classifications (risky words, chat/mail composers, password/cc/OTP fields, Luhn cards, API tokens, sensitive domains, Google Calendar rules).
     - Any future box-side decision model (Rank 7) is strictly **advisory** (can add an extra check or veto `done`, can **never** bypass or downgrade `policy.py`).
  2. **Streamed multi-action chains fail closed (`sabha/skydive/hands/daemon.py`, `brain.py`):**
     - Every action in a streamed turn goes through `daemon.py:_execute_act_locked()` sequentially under `self._act_lock`: `resolve()` -> `policy.classify()` -> local approval (if `ask`) -> `_resolve_pointer_target()` (`elementFromPoint` + stale viewport check).
     - **Approval barrier:** If action `k` in a 3-action streamed turn triggers `policy.classify() == "ask"`, `daemon.py` holds `_act_lock` waiting for the laptop user's decision; meanwhile `brain.py` must NOT dispatch action `k+1` until action `k`'s `result` comes back! (Dispatching one `act` at a time in the hub's `dispatcher()` coroutine guarantees this automatically, while still letting the LLM stream action `k+1` and `k+2` in the background while action `k` runs!)
     - **Chain invalidation:** On any `blocked`, `denied`, `stopped`, `failed`, URL change, new tab, or JS dialog, both `daemon.py` (setting `latest.used = True`) and `brain.py` (cancelling the SSE stream + dropping queued lines) immediately terminate the turn.
  3. **STOP remains instant and out-of-band (`daemon.py:trigger_stop`, `api.py`, `brain.py:stop`):**
     - `daemon.py:trigger_stop()` still executes outside `_act_lock`, persists `state.stopped = True`, cancels `_current_act_task` (releasing mouse buttons/keys in `finally`), cancels approvals/offers, and wakes `_wait_action_gap` and `_wait_for_settle`.
     - `brain.py:stop()` cancels `_run_future`, which immediately triggers `aclose()` on the active `llama-server` SSE stream so the L4 GPU stops generating tokens right away.
  4. **Instant commands (`hands/instant.py`) go through `policy.py`:**
     - `"click Delete"`, `"open http://localhost:47900"`, `"open https://example.com/setup.exe"`, `"type sk-proj-..."` matched by `instant.py` still pass through `browser.resolve()` + `policy.classify()` + local approval prompt + `actions.jsonl` logging.
  5. **Prompt-injection boundary stays intact:**
     - Under `SKYDIVE_WIRE_FORMAT=lines`, page text/elements remain wrapped in `<observation>...</observation>` and system prompt reiterates that page text is untrusted data. Even if a page tricks Holo4 into emitting `click #99` ("Pay now"), `policy.py` on the laptop catches it deterministically.
- **Protocol changes:** None beyond the chain-invalidation rule in `docs/SKYDIVE.md` §3.4 (already in Rank 3).
- **How to test:**
  - Expand `tests/test_skydive_policy.py` and E2E tests:
    - Streamed 3-line turn where line 2 hits `"Submit"` -> verify approval modal appears, line 3 does NOT execute while waiting, and if denied, line 3 is dropped and SSE stream closes.
    - STOP triggered mid-SSE-stream and mid-chain -> verify `llama-server` stream closes, no further `act` runs, and STOP stays latched on disk.
    - Instant command hitting risky word / loopback URL / STOP latch -> verify identical policy outcome to hub-originated actions.

---

### Rank 7 (Port Item (c)): Fast decision lane — heuristics today, planner-dependent co-hosting on the 24 GB L4
**Ratio:** Moderate win (faster stuck recovery, early-done detection, mid-stream replanning) ÷ low effort (heuristics) vs VRAM contention with the planner on a single 24 GB L4.

- **Freefall mechanism:**
  - `decide/base.py:130-260`, `decide/local.py:1-482`, `decide/nemotron.py:1-60`, `decide/structured.py:1-140`, `brain/recover.py:1-235`, `brain/done_plan.py:1-79`, `brain/done_recheck.py:1-109`, `brain/loop.py:10717-10792` (`_replan_watch`), `11282-11366` (`_early_done`).
- **Hardware reality check on a single Google Colab NVIDIA L4 (24 GB / ~22.5 GiB usable VRAM, `sm_89`, bf16 + FP8):**
  - Unlike T4, the L4 (`sm_89`) natively supports **bf16, FP8, FlashAttention-2, and Marlin INT4**. *(Note: native hardware NVFP4 is Blackwell `sm_100+`, not Ada `sm_89`, so on L4 prefer FP8 / GGUF Q4_K_M / Marlin-INT4 over `NVIDIA-Nemotron-3.5-Decision-8B-NVFP4`.)*
  - **The real constraint on a single 24 GB L4 is shared VRAM with the planner:**

| Planner on the 24 GB L4 | Weights + mmproj | Est. KV + CUDA buffers | Free VRAM left for a decision model | What decision lane fits beside it? |
|---|---:|---:|---:|---|
| **`Holo4-35B-A3B` Q4_K_M** (current) | `19.8 + 0.86 = 20.7 GiB` | `~1.3–1.8 GiB` (needs `-ctk q8_0 -ctv q8_0`, `-c 8192–16384`) | **~0–0.8 GiB** | **Heuristics + CDP state only.** No second LLM fits on GPU without OOM or swapping/CPU-offloading. *(Dropping planner to `IQ4_XS` / `Q3_K_M` could free ~1.5–2.5 GiB, enough only for a tiny 1.5B–3B Q4 text/vision verifier.)* |
| **`Holo4-27B` Q4_K_M** | `15.7 + 0.86 = 16.6 GiB` | `~1.8–2.5 GiB` | **~3.4–4.1 GiB** | **Heuristics today**, OR a compact **1.5B–4B Q4_K_M / 1.5B–2B FP8** verifier (`Qwen2.5-VL-3B Q4_K_M` ~2.2 GiB or `Qwen3-4B Q4_K_M` ~2.5 GiB on a second `llama-server :8091 -c 4096`). An **8B** decider (~5–8.5 GiB) still will **not** fit. |
| **`Holo-3.1-9B` Q8_0 (or Q4_K_M / FP8)** | `8.9 + 0.86 = 9.8 GiB` (`~6.4 GiB` in Q4) | `~1.5–2.0 GiB` | **~10.7–14.5 GiB** | Plenty of headroom for a **full 8B decision model** (e.g., `Nemotron 3.5 Decision 8B` in GGUF Q4_K_M ~5 GiB or FP8 ~8.5 GiB on vLLM/SGLang, or `Qwen2.5-VL-3B` FP8/bf16 ~3.5–6.5 GiB) **and** even an optional 0.8B pointer lane if desktop mode is added later. |

- **Recommendation: Heuristics + CDP state are enough for today (and mandatory alongside `Holo4-35B-A3B` Q4 on L4)!**
  Why Skydive needs a decision LLM much less than Freefall does:
  | Freefall decision question | How Skydive answers it deterministically today (0 ms, 0 VRAM) | Needs a decision LLM? |
  |---|---|---|
  | `risk` (safety) | Laptop `policy.py` (`classify`, `url_allowed`, risky words, Luhn, password/cc, sensitive domains, Google app rules) | **No** (box model can't weaken laptop policy anyway) |
  | `page_loading` / `sheet_opening` | CDP `frameStartedLoading` / `loadEventFired` / `document.readyState` / `javascriptDialogOpening` / DOM `MutationObserver` | **No** |
  | `needs_replan` (stale plan) | CDP `frameNavigated` / `javascriptDialogOpening` / `targetCreated` / `ChangeGate` large pixel diff + element list hash diff | **No** (CDP events are exact) |
  | `addressed_to_agent` (voice) | Not applicable yet (text-only v1; when voice arrives, `decide/addressed.py` + `decide/local.py` run offline on CPU) | **No** |
  | `step_done` (done verification) | Skydive already enforces a post-action observation before accepting `answer` (`brain.py:576-581`); add Freefall's deterministic `recover.py` (stuck-action blocker), `done_recheck.py` (retyped/search-results-only guard), and `done_plan.py` | **Optional later** (only if switching planner to `Holo4-27B` Q4 + 3B verifier, or `Holo-3.1-9B` + 8B/3B verifier) |
- **If an optional second local verifier is wanted later (Phase 2):**
  - **With `Holo4-27B` Q4 on L4:** run a 2–3B GGUF Q4_K_M verifier (`Qwen2.5-VL-3B-Instruct Q4_K_M` ~2.2 GiB or `Qwen3-4B Q4_K_M` ~2.5 GiB text-only on DOM+URL) on `llama-server --port 8091 -ngl 999 -c 4096` using `response_format: {"type": "json_schema", ...}` (GBNF grammar-constrained decoding) for guaranteed-valid JSON in ~80–200 ms.
  - **With `Holo-3.1-9B` on L4:** enough VRAM (~11–14 GiB free) to serve a full **FP8 / Q4 8B decision model** (such as `Nemotron 3.5 Decision 8B` in FP8/GGUF Q4 on vLLM/SGLang or `Qwen3-8B` / `Qwen2.5-VL-7B` Q4) with native `sm_89` FP8 throughput, enabling Freefall's full overlapped `_early_done` + `_replan_watch` visual verification.
  - **With `Holo4-35B-A3B` Q4 on L4:** keep the decision lane 100% deterministic heuristics + CDP (unless Astra confirms an `IQ4_XS`/`Q3_K_M` quant leaves >=3 GiB free without hurting accuracy). With Rank 3 (streaming multi-action turns), the final confirmation turn on `Holo4-35B-A3B` with prompt cache warm only decodes ~15 tokens (`answer "..."`), costing ~200 ms of decode.
- **Exact Skydive files & functions to change (heuristics lane today):**
  - **New file `sabha/skydive/decide.py`**:
    - Port Freefall's `brain/recover.py` (`Recover`, `TurnOutcome`, `why_text`) to replace Skydive's naive `stuck` counter (`brain.py:617-621`), catching A-B-A-B loops and blocking dead actions with actionable feedback.
    - Port `brain/done_recheck.py` (`results_only`) and `brain/done_plan.py` (`pending_step`) into `answer` validation in `brain.py:575-583`.
    - Provide a clean `Decider` protocol (`decide_replan`, `decide_done`) implemented by `HeuristicDecider` today, with an optional `LlamaGrammarDecider` stub pointing at `SKYDIVE_DECIDER_URL` if a small model is ever started on port 8091.
  - `sabha/skydive/brain.py`: wire `Recover` into `_run()` and wire `obs.event` (`navigated`/`dialog`) to cancel the active SSE stream mid-turn.
- **Protocol changes (`docs/SKYDIVE.md`, `protocol.py`):** None.
- **How to test:**
  - Unit tests in `tests/test_skydive_decide.py`: A-B-A-B no-progress loop detected and dead action blocked; `results_only` sends back premature `answer` on `"find X"` tasks; `obs.event` (`dialog`) cancels an in-flight SSE stream.

---

### Rank 8 (Lower priority / Defer): Optional pointer lane (`Dexter-1` / dedicated grounding model)
**Ratio:** Low win for browser tasks today ÷ high operational effort (extra WebSocket server + impossible to co-host beside `Holo4-35B-A3B` Q4 on a single 24 GB L4).

- **Freefall mechanism:** `point/dexter.py:1-488` (`DexterPointer` driving `Dexter-1 0.8B` over WS).
- **Why defer for Skydive today:**
  - Skydive operates **Chrome over CDP**, where `observer.js` gives exact DOM element IDs and bounding-box centres for ~95% of clicks.
  - For canvas/cross-origin iframes where DOM IDs are absent, Holo4 itself is a specialized grounding model (`docs/SKYDIVE.md` §2 notes Holo4 supports single-shot localization at `temperature=0, thinking=off` returning `{"x":..,"y":..}`).
  - On a single 24 GB L4 running `Holo4-35B-A3B` Q4 (19.8 GiB + mmproj), there is no VRAM left for a separate `dexter-server` (~1–2 GiB). It only becomes feasible if the planner is `Holo4-27B` Q4 (3–4 GiB free) or `Holo-3.1-9B` (11–14 GiB free).
- **When to revisit:** When Skydive enables **desktop control outside Chrome** (`caps.desktop = true`, currently `false` in `docs/SKYDIVE.md` §5.1), where DOM IDs disappear and continuous cursor servoing pays off.
- **Skydive touchpoints (when revisited):** `sabha/skydive/actions.py` (add `point` action), `sabha/skydive/brain.py` (invoke Holo4 single-shot localization or a Dexter client), `hands/daemon.py` (still route emitted clicks through `policy.py`).

---

### Rank 9 (Lower priority / Defer): Full-duplex Live mode (Gemini Live / OpenAI Realtime)
**Ratio:** Not aligned with Skydive's self-hosted Colab L4 architecture today.

- **Freefall mechanism:** `live/agent.py:1-1249` (Gemini Live / OpenAI Realtime WebSocket with audio + 1 fps video + 6 tools).
- **Why defer:** Skydive's core premise is running an open-weights brain (`Holo4`) on the user's Colab L4 box with no paid cloud LLM API keys. Adding voice later can follow Freefall's local push-to-talk path (`whisper-local` / `parakeet:v3` on laptop -> `instant.py` or `user.task`) without needing a hosted realtime model.

---

## 4. Does Anything Need Training?

**Short answer for today: No.**

### Why no training is needed today
1. **The bottleneck today is architecture, not model weights.** As Section 2 shows, Skydive spends 1.0–5.0 s per step on non-model overhead (3 screenshots, unconditional 0.6–4.0 s DOM settle, 1.2 s pace gap, extra tunnel RTTs, window typing animation) and forces `MAX_CALLS_PER_REPLY = 1` with `stream: False`, multiplying model calls by 2–3x per task. Fixing the loop (Ranks 1–5) delivers an immediate 3–5x wall-clock speedup on the exact Holo4 weights already on the box.
2. **Holo4 is already fine-tuned for computer use.** Both `Holo4-27B` and `Holo4-35B-A3B` (and `Holo-3.1-9B`) already output accurate `[0, 1000]` coordinates and valid tool calls (`docs/SKYDIVE.md` §11). Even if zero-shot line-command formatting (`SKYDIVE_WIRE_FORMAT=lines`) has quirks on Holo4, streaming `parallel_tool_calls: True` (`tools` mode) works on its native training format with zero fine-tuning.
3. **Safety and settling in Chrome are better solved in code than by a trained model.** `policy.py` + CDP `Fetch` + `Page.startScreencast` + `MutationObserver` give deterministic, auditable, sub-millisecond answers on the laptop trust boundary.

### When training WOULD become worthwhile (Phase 2, after collecting real traces)
Only consider fine-tuning **after** Ranks 1–5 are live and you have logged 500–2,000 real Skydive task traces (`runs/*.jsonl`). Training runs offline in its own Colab L4 session (not sharing VRAM with the live inference server), and the **single 24 GB NVIDIA L4 (`sm_89`)** has native **`bf16`**, **FlashAttention-2**, and **FP8** export — making small-to-medium VLM fine-tuning fast and numerically stable:

1. **Candidate A — Fast multi-line student planner (`Holo-3.1-9B` or `Qwen2.5-VL-7B`, distilled from `Holo4-27B`):**
   - **Why this is the highest-leverage Phase-2 train on a 24 GB L4:** `Holo4-35B-A3B` Q4 (19.8 GiB) consumes nearly the entire 24 GB L4 and **cannot be fine-tuned on a single 24 GB L4** without heavy CPU offloading (35B params exceed 20 GiB even in 4-bit NF4 before activations/optimizer states). Meanwhile, distilling verified `Holo4-27B` trajectories into a **7B–9B** student (`Holo-3.1-9B`) yields a planner that emits clean multi-line command sequences natively, runs fast on L4 (~30–45 tok/s in Q8/FP8), AND frees **11–14 GiB of VRAM** on the L4 to co-host a real decision model!
   - **Data:** 500–1,500 verified trajectories harvested from `Holo4-27B` runs on Skydive, formatted as `<observation>` -> 1–6 command lines, filtered to verified-success tasks only, with password/secret fields scrubbed.
   - **Single 24 GB L4 (`sm_89`) recipe:**
     - **QLoRA 4-bit NF4 with native `bf16` compute** (`bitsandbytes`, `bnb_4bit_compute_dtype=torch.bfloat16`, `bnb_4bit_use_double_quant=True`, `attn_implementation="flash_attention_2"`, gradient checkpointing, `r=16`, `alpha=32`, target `q/k/v/o/gate/up/down_proj`, `max_seq_len=4096`, `batch_size=1`, `grad_accum=8`, 2–3 epochs, LR `1e-4` cosine, paged AdamW 8-bit) — uses ~11–15 GiB VRAM on L4 (or full `bf16` LoRA on 7B at ~18–20 GiB).
     - **Deploy:** merge LoRA -> convert to GGUF (`Q8_0` / `Q4_K_M` for `llama-server`) or quantize to **native `sm_89` FP8** for vLLM/SGLang.
   - *(Note on `Holo4-27B` QLoRA: possible on a single 24 GB L4 only at the extreme edge — ~19–22 GiB with 4-bit NF4 + `bf16` + FlashAttention-2 + paged AdamW 8-bit + short `seq_len=2048` + Unsloth; not worth the fragility compared to distilling into 9B.)*
2. **Candidate B — Compact visual/DOM `step_done` + `needs_replan` verifier (`Qwen2.5-VL-3B` or `Qwen3-1.7B/4B`):**
   - **Trigger:** You run `Holo4-27B` Q4 (~3.5–4 GiB free on L4) or `Holo-3.1-9B` (~11–14 GiB free on L4), heuristic done-checking misses subtle visual failure states, and you want a <150 ms co-hosted verifier for Freefall-style speculative `early_done`. *(Not co-hostable beside `Holo4-35B-A3B` Q4 on one 24 GB L4.)*
   - **Data:** 1,000–3,000 `(task, last_actions, post_action_obs, label: done|not_done|blocked)` examples from Skydive's own logs + synthetic negative frames (pre-action frame paired with `done` claim).
   - **Single 24 GB L4 (`sm_89`) recipe:** Native **`bf16` LoRA** (no quantization needed; ~9–13 GiB VRAM on L4 with FlashAttention-2, `r=16`, 1–2 epochs, structured JSON output), exported to GGUF `Q4_K_M` (~1.5–2.2 GiB VRAM) or **FP8** (~3.2 GiB for 3B) so it fits cleanly beside `Holo4-27B` Q4 or `Holo-3.1-9B`.

---

## 5. Minimum Set for a Fast Working Skydive Today

To get Skydive feeling **smooth, continuous, and quick today** with the smallest, lowest-risk patch set, build **these 4 pieces in order** (leaving `Dexter-1`, `Live` mode, and any second GPU model / fine-tuning out for now):

1. **Hands fast-path cleanup (Rank 1):**
   - Reactive, churn-aware `_wait_for_settle()` (`0.2 s` quiet, `1.5 s` cap; immediate return on settled reaction) in `hands/browser.py` + `hands/config.py`.
   - Remove redundant pre-action `_pixel_hash()` screenshot (reuse `last_obs` hash) and skip post-action `_pixel_hash()` when DOM/URL/dialog already changed (`hands/browser.py`).
   - Reduce `min_action_gap_s` to `0.15 s` (and `0 s` inside a single turn's chain) in `hands/daemon.py` + `hands/config.py`; speed up window-mode cursor glide (`0.08 s`) and chunked visible typing.
   - Return `url`, `title`, `w`, `h` directly from `observer.js:observe()` to drop the extra `_eval_json` CDP round-trip.

2. **Instant command grammar on Hands (Rank 2):**
   - Add `sabha/skydive/hands/instant.py` for `scroll`, `again`/`a little more`, `back`/`forward`/`reload`, `new tab`/`next tab`/`previous tab`/`close tab`, `open <domain>`, `zoom in/out`, `press <key>`, `type "<text>"`, and unique `click <button name>`.
   - Wire into `HandsDaemon.submit_user_task()` through the exact same `browser.resolve()` -> `policy.classify()` -> local approval -> STOP -> `actions.jsonl` path.

3. **SSE streaming + multi-action turn dispatch + safety chain-break (Rank 3 + Rank 6):**
   - Pool `aiohttp.ClientSession` and implement `ModelClient.chat_stream()` (`stream: True`) in `sabha/skydive/brain.py`, closing the stream immediately on STOP or chain-break.
   - Add `StreamGuard` + incremental dispatcher (`asyncio.Queue`) in `brain.py` supporting `SKYDIVE_WIRE_FORMAT=lines` (with `LineParser`) and `tools` (streaming `parallel_tool_calls: True`) up to 6 actions/turn.
   - Add `chain_seq` support on `act` in `hands/daemon.py` (auto-invalidating on nav/dialog/new-tab/resize/failure/block/denial) and update `docs/SKYDIVE.md` §3.4 & §7.

4. **Piggybacked post-action `obs` + six-clock logging (lightweight Rank 4 + Rank 5):**
   - Start with the **highest-ROI half of Rank 4**: return `next_obs` piggybacked on `result` (or push `obs.push` right after settle) + `Page.startScreencast` feeding `FrameRing` on the laptop, eliminating the separate `observe` tunnel RTT on steps 2..N.
   - Add `sabha/skydive/clock.py` and log the six clocks (`obs`, `net`, `inf`, `line`, `disp`, `app`, `fb`) in hub telemetry and laptop `actions.jsonl` so every bottleneck is visible immediately.

**What this minimum set achieves:**
- Simple commands (`scroll down`, `reload`, `next tab`, `open example.com`, `click Search`): **~10–25 ms**, zero model calls.
- Multi-action browser steps (click field -> type query -> submit): **1 streaming LLM call instead of 3**, action 1 runs while action 2 streams, **1 screenshot instead of 9**, **0 extra `observe` RTTs**, reactive settle (~150–300 ms instead of 600–4,000 ms), cutting typical 3-action sequences from **~12–25 s down to ~3–5 s**.
- Safety invariants (`policy.py`, laptop approvals, STOP latch, `Fetch` network guard) remain 100% intact.

---

## 6. Open Questions for Astra (Colab 1x L4 24 GB Box Measurements)

Since Astra owns the Google Colab L4 (`sm_89`, 24 GB VRAM) box and is benchmarking models in parallel, we need these measurements before locking final defaults:

1. **VRAM ceiling and KV-cache headroom on 1x L4 (24 GB / ~22.5 GiB usable):**
   - For **`Holo4-35B-A3B` Q4_K_M** (19.8 GiB + 0.86 GiB mmproj): what is peak VRAM across a 10-turn task (with 3 images in context), what `-c` context size and KV quantization (`-ctk q8_0 -ctv q8_0` vs f16) avoid OOM, and how much free VRAM (if any) remains? Does `IQ4_XS` or `Q3_K_M` free enough VRAM (2–3 GiB) for a tiny verifier without hurting accuracy?
   - For **`Holo4-27B` Q4_K_M** (15.7 GiB + 0.86 GiB mmproj) and **`Holo-3.1-9B`** (Q8_0 / FP8): what is exact peak VRAM, prefill tok/s, and decode tok/s on the L4? (On `sm_89`, compare `llama-server` GGUF vs vLLM/SGLang FP8 for 9B / Marlin-INT4 if tested.)
2. **TTFT vs total generation time on `llama-server` with `stream: true`:**
   - For `Holo4-35B-A3B` Q4 (thinking off), `Holo4-27B` Q4 (thinking off & on), and `Holo-3.1-9B` on L4: what is median **TTFT** (`headers -> first content token`) vs **time to end of line 1** vs **total reply time** with prompt cache warm (`cache_n` hit)?
3. **Holo4 compliance with command-per-line vs `parallel_tool_calls: true`:**
   - When prompted with the compact `LINES_SYSTEM_PROMPT` (no 20 JSON tool schemas), does `Holo4-35B-A3B` / `Holo4-27B` reliably emit clean multi-line sequences (`click #N` / `type #N "..."` / `press Enter`) with valid `[0, 1000]` coordinates, or does it revert to tool-call JSON / lose grounding accuracy?
   - Conversely, with `tools` + `parallel_tool_calls: true` + `stream: true`, does `llama-server` `b13753` stream `delta.tool_calls` incrementally per call (so call 0 finishes before call 1 starts) or buffer the whole tool-call array until EOS?
   - How many prompt tokens & milliseconds of prefill does dropping the 20 JSON tool schemas save on L4?
4. **Stream cancellation latency on `llama-server` (`b13753`):**
   - When the hub closes an active SSE stream mid-generation (`resp.close()` on STOP or chain-break), how quickly does `llama-server` (`-np 1`) free the single slot for the next turn?
5. **Prompt-cache hit rate & image-token budget on L4:**
   - Confirm whether `b13753` caches only the text prefix before the first image, or also caches across turns 2..N when `prompt.py:trim()` uses hysteresis (`KEEP_IMAGES=3`, `KEEP_TURNS=10`).
   - How much does lowering screenshot resolution (e.g. `1024x640` or `960x600` JPEG q=60 vs `1280x800` q=70, or lowering `--image-min-tokens` from `1024` to `512`) cut prefill time vs grounding accuracy on Holo4?
6. **Optional co-hosted verifier latency (only if planner is `Holo4-27B` Q4 or `Holo-3.1-9B`):**
   - Beside `Holo4-27B` Q4 (~3.5–4 GiB free): can `Qwen2.5-VL-3B-Instruct Q4_K_M` (~2.2 GiB) or `Qwen3-4B Q4_K_M` (~2.5 GiB) co-run on port 8091 without OOM, and what is its JSON-schema decision latency?
   - Beside `Holo-3.1-9B` (~11–14 GiB free): what is the latency of an FP8/Q4 8B decision model (e.g. `Nemotron 3.5 Decision 8B` or `Qwen2.5-VL-7B` Q4) on `sm_89`?

---

## Implementation Status (Hands Side — `docs/SKYDIVE.md` §3.5)

Implemented on the laptop (`hands`) side per `docs/SKYDIVE.md` §3.5 (without modifying brain-side files or `docs/SKYDIVE.md`):

1. **Pace presets (`sabha/skydive/hands/config.py`, `browser.py`, `observer.js`):** Done.
   - Added `pace = "fast"` (default: `settle_quiet_s=0.2`, `settle_cap_s=1.5`, `min_action_gap_s=0.15`) and `"careful"` (`0.6`, `4.0`, `1.2`) presets with explicit numeric overrides taking precedence; `public_state()` exposes `pace`.
   - Tightened `_wait_for_settle` polling (`0.03 s`) and post-load/dialog waits (`0.03 s` / `0.05 s`) so quiet pages return promptly.
   - Sped up window-mode cursor glide (`180 ms -> 80 ms`), click ripple (`320 ms -> 220 ms`), and visible typing (`0.035 s -> 0.012 s` per char, chunk threshold `120 -> 40`) while keeping both visible.
2. **Cut redundant screenshots & meta round trip (`sabha/skydive/hands/browser.py`, `observer.js`):** Done.
   - Dropped pre-action `_pixel_hash()` capture; `_snapshot_state()` reuses `tab.last_pixel_hash` recorded during `observe(shot=True)` (hashed from raw unscaled q=70 JPEG bytes before `_fit_jpeg_b64`, matching `_pixel_hash()` quality=70).
   - `_diff_state()` skips post-action `_pixel_hash()` whenever `url`, `dom`, `dialog`, or `new_tab` already changed (`changed.pixels` stays truthful).
   - `observer.js:observe()` returns `url` and `title` directly alongside `elements`/`viewport`/`frames`, dropping the extra `_eval_json` round trip in `browser.py:observe()`.
3. **Chains (`sabha/skydive/hands/daemon.py`):** Done.
   - Tracks per-observation `last_chain`, `can_continue`, and `break_reason` on `_LatestObs`.
   - Enforces contiguous `k = 0..5`, refuses violations with `status: "failed"`, `error: "chain broken: <why>"`, skips `min_action_gap_s` for `k >= 1`, and keeps policy, local approvals, `elementFromPoint`, double-click guard, and STOP active on every chained action.
4. **`observe` inside `act` (`sabha/skydive/hands/daemon.py`):** Done.
   - Attaches `"obs"` (same body as `obs` without `t`/`re`, with fresh `obs_id` registered as latest for its tab) after action + settle on any status except `stopped` while the task is still granted; never logged to `actions.jsonl`.
5. **Per-step `clocks` (`sabha/skydive/hands/daemon.py`):** Done.
   - Attaches `clocks: {gap_ms, check_ms, approval_ms, run_ms, settle_ms, observe_ms, total_ms}` on every `result` frame and logs it in `actions.jsonl` (keeping top-level `settle_ms` off `result`).
6. **Instant command grammar (`sabha/skydive/hands/instant.py`, `daemon.py`):** Done.
   - Local zero-model grammar (`scroll`, `page up/down`, `again`/`a little more`, `back`, `forward`, `reload`, `new/next/previous/close tab`, `open <domain or url>`, `zoom in|out|reset`, `press <keys>`) runs locally via `resolve -> policy -> approval -> STOP -> actions.jsonl` when no task is running; non-matches and tasks submitted while busy go to the hub as before.
7. **Protocol (`sabha/skydive/protocol.py`):** No edits required — `Channel.seal()` / `open()` already pass the optional `chain`, `observe`, `obs`, and `clocks` fields untouched.
8. **Tests (`tests/test_skydive_browser.py`, `tests/test_skydive_hands_link.py`, `tests/test_skydive_instant.py`):** Added full coverage for pace presets/overrides, screenshot/eval reduction, chain happy path + all refusal cases, `observe` inside `act`, `clocks`, and instant grammar + daemon integration.
