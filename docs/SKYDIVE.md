# Sabha Skydive: a computer-use agent with its brain on Kaggle

Status: design v1 (branch `skydive_sabha`). This file is the contract between the hub side
(`sabha/skydive/`, runs on the Kaggle box) and the laptop side (`sabha/skydive/hands/`). If code and
this file disagree, fix one of them in the same commit.

## 1. What it does

You type (or later say) a task in the Sabha UI or in the local console on your laptop. The brain on the
Kaggle box looks at an agent-owned Chrome on your laptop, decides one step at a time with a computer-use
model on the box's GPUs, and the hands on your laptop carry each step out. You keep working in your own
Chrome: the agent has its own Chrome instance, its own profile and its own tabs, and it never moves your
mouse or types on your keyboard.

```
laptop (Windows/macOS/Linux, no GPU used)              Kaggle box (2x T4)
┌─────────────────────────────────────────┐            ┌────────────────────────────────────────────┐
│ hands daemon  (python -m sabha.skydive.hands)        │ Sabha hub (aiohttp)                        │
│  ├─ agent Chrome: own --user-data-dir,  │  WSS out   │  ├─ /api/skydive/link   hands socket (HMAC) │
│  │  CDP on 127.0.0.1 only               │ ─────────> │  ├─ brain: one agent loop per task          │
│  ├─ policy + approvals + STOP (local)   │  (tunnel)  │  ├─ /api/skydive/*      REST for the UI      │
│  ├─ console  http://127.0.0.1:47900     │            │  ├─ rendezvous publisher (ntfy, encrypted)   │
│  ├─ rendezvous watcher (ntfy)  <────────┼── ntfy ────┤  └─ llama-server: Holo4-27B Q4, both GPUs   │
│  └─ launcher: starts a GPU box          │            └────────────────────────────────────────────┘
└─────────────────────────────────────────┘
```

Design rules, taken from what made NightFoll, Benson and ZeroDive work and from the bugs of the clones
they list:

1. **Models propose, code decides.** Every action passes deterministic checks on the laptop before it runs.
2. **Check after acting.** Each step returns what changed. "Done" is accepted only after a fresh look at
   the screen that came after the last action (MiniSkydive: removing the check after acting cut OSWorld
   from 47.5 to 21.7).
3. **Text first, pixels when needed.** Every observation carries the page's interactive elements as a
   numbered list (from the DOM) plus a screenshot. A click by element id hits the element's exact centre;
   a click by coordinates snaps to the element under the point.
4. **The laptop is the trust boundary.** The box can be restarted, the tunnel can be replaced, a web page
   can lie. The hands enforce the policy and the approvals themselves, and accept commands only from a
   peer that proves it holds the pairing key.
5. **Never pretend.** If a step fails, the model is told exactly what ran and what did not.

## 2. Model

| Box | Model | Serving | Why |
|---|---|---|---|
| Kaggle 2x T4 (default) | `Hcompany/Holo4-27B-GGUF` q4_k_m (15.7 GiB) + mmproj f16 (0.86 GiB) | llama.cpp `llama-server`, layer split over both GPUs | Built for computer use on Qwen3.8-27B; OSWorld 85.2% on the maker's card. Licence CC BY-NC 4.0: personal use only. |
| Kaggle 2x T4 (fast option) | `Hcompany/Holo4-35B-A3B-GGUF` q4_k_m (19.8 GiB) | same | Apache-2.0, 3B active, faster, weaker (OSWorld 2.0: 30.9% vs 61.7%). |
| Colab 1x T4 | `Holo-3.1-9B` Q8_0 GGUF (8.9 GiB) | same, one GPU | The 27B does not fit one T4. |

T4 is sm75: no bf16, no FP8/NVFP4, no Marlin. That rules out the official FP8/NVFP4 checkpoints and points
to GGUF on llama.cpp. The box runs the pinned llama.cpp release `b13753` (`ubuntu-cuda-12.8-x64` plus its
`cudart` archive, both checked against pinned sha256): its CUDA build carries PTX, which the driver compiles
for sm_75 on first use (about 90 s, once; the kernels stay in `CUDA_CACHE_PATH`, sized 4 GiB, and the box sends
one warm-up request at boot so no task pays it). Building from source (`-DGGML_CUDA=ON
-DCMAKE_CUDA_ARCHITECTURES=75 -DGGML_CUDA_NO_VMM=ON`; Kaggle's image has no libcuda stub, so VMM linking fails)
is the fallback, or `SKYDIVE_LLAMA_BUILD=source`; it takes about an hour on Kaggle's 4 cores.

Two traps seen on the box: the release's libraries must be put in front of Kaggle's `LD_LIBRARY_PATH`, never in
place of it (the driver's `libcuda.so.1` is on `/usr/local/nvidia/lib64`); without it the CUDA backend does not
load and llama-server runs the whole model on the CPU while reporting healthy. So before starting it, the box
asks `llama-server --list-devices` and refuses to go on if it sees no CUDA device.

Server: `llama-server -m q4_k_m.gguf --mmproj mmproj.f16.gguf --alias holo4 -ngl 999 --split-mode layer
--tensor-split 1,1 -c 32768 -np 1 -fa on --jinja --reasoning-format deepseek --image-min-tokens 1024 --metrics
--port 8090 --host 127.0.0.1` (one slot: with an mmproj, llama.cpp turns off cache reuse and context shift, and
one task runs at a time anyway; `--image-min-tokens 1024` because llama.cpp warns that Qwen-VL grounding needs
it). Measured numbers go in section 11.

### Model conventions (from H Company's docs for Holo)

- Coordinates are integers in [0, 1000], normalised to the image that was sent, origin top-left.
  `x_css = round(x / 1000 * image_width_css)`. Send and scale against the same image bytes.
- Agent loop: function calling with `tool_choice: "required"`, `temperature 0.8`, thinking on
  (`chat_template_kwargs: {"enable_thinking": true}`). Past reasoning is not sent back.
- Screenshots go in a `user` message:
  `[{"type":"text","text":"<observation>\n"}, {"type":"image_url",...}, {"type":"text","text":"\n</observation>"}]`.
  Keep the last 3 images; older ones become `{"type":"text","text":"[screenshot evicted]"}`.
- A reply without a tool call is not a stop: append it and continue (with a reminder to call a tool).
- Single localisation calls (used for "where is X"): temperature 0, thinking off, output `{"x":..,"y":..}`.

## 3. Connection

### 3.1 Pairing key

One secret, `SKYDIVE_KEY`: 32 random bytes, written as 64 hex characters. `python -m sabha.skydive.hands
pair` creates it on the laptop (stored in the hands config, section 6) and prints it once so you can add it
as a Kaggle Secret named `SKYDIVE_KEY` (attached to the Sabha notebook). Everything else is derived from it
with HMAC-SHA256, `H(label) = HMAC(key, label)`:

| Derived | Label | Use |
|---|---|---|
| topic | `"skydive/topic"` | ntfy topic: `"skd-" + hex(H)[:24]` |
| enc key | `"skydive/enc"` | AES-256-GCM key for rendezvous messages |

The hub refuses `/api/skydive/link` when it has no `SKYDIVE_KEY`. The key lets the box talk to the laptop; it
grants nothing on its own: the laptop accepts tasks and approves risky steps itself (section 5).

### 3.2 Rendezvous: how the laptop finds the box at once

The hub knows its public URL once the tunnel is up. It then publishes to `https://ntfy.sh/<topic>` (server
configurable) the message body `base64url(nonce12 || AESGCM(enc_key, nonce12, json, aad="skydive/v1"))`
where json is `{"v":1,"url":"https://….trycloudflare.com","box":"<boot id>","ts":<epoch>}`. The URL is the bare
origin (no token, path, query or fragment). The boot id is random per hub start and is repeated in the sealed
`ready` frame. The hub republishes every 10 minutes and whenever the URL changes (ntfy.sh allows 250 messages
a day per sender; this is at most ~150).

The hands keep one streaming subscription `GET <server>/<topic>/json?since=25m` (one JSON per line; resume
with `since=<last message id>` after a drop, back off on HTTP 429), decrypt every message, drop the ones that
fail authentication or are older than 25 minutes, and remember the newest. When not connected they dial the
newest URL; a new announcement never replaces a healthy connection. The last good URL is cached on disk, and
a URL can also be set by hand in the console or the config.

### 3.3 The link socket

The hands dial `wss://<host>/api/skydive/link` (no Sabha token: this path is exempt from the token check
and authenticated by the handshake below). Frames are JSON text, at most 8 MiB.

Handshake (`hex` = lowercase hex, `nonce` = 16 random bytes in hex):

1. hands → `{"t":"hello","v":1,"device":"<hostname>","nonce":Nh,"caps":{"desktop":false,"chrome":"159.0"}}`
2. hub → `{"t":"challenge","nonce":Nb,"proof":hex(HMAC(key,"hub|"+Nh+"|"+Nb))}`
3. hands check the proof (constant time; on failure close and do not retry that URL for 5 minutes) →
   `{"t":"auth","proof":hex(HMAC(key,"hands|"+Nb+"|"+Nh))}`
4. hub checks → `{"t":"ready","session":"<id>","boot":"<boot id>"}`, the first sealed frame. Both derive
   `skey = HMAC(key,"session|"+Nh+"|"+Nb)`.

The pre-auth steps have a 10 s deadline each. The `device` and `caps` of the hello are untrusted until the
handshake ends; the hands repeat their capabilities in the first sealed `status` frame.

After `ready` every frame in both directions carries `"seq"` (starts at 1 per direction, strictly
increasing) and `"mac": hex(HMAC(dkey, canonical))`, where `dkey` is `HMAC(skey,"dir|hands->hub")` or
`HMAC(skey,"dir|hub->hands")` for the frame's direction (so a frame cannot be bounced back to its sender)
and `canonical` is the frame without `mac`,
serialised with `json.dumps(obj, sort_keys=True, separators=(",",":"), ensure_ascii=False)` as UTF-8. A
frame with a bad mac or a non-increasing seq closes the socket. `sabha/skydive/protocol.py` implements all
of this; both sides import it.

Liveness: either side sends `{"t":"ping"}` every 15 s; no frame for 45 s means dead. The hands reconnect
with backoff 1, 2, 4, 8, 16, 30 s (plus up to 30% jitter), re-reading the rendezvous each time. A new
session from the same device replaces the old one on the hub.

### 3.4 Messages after `ready`

Requests carry `"id"` (string); the answer to a request has `"re": <id>`.

| From | `t` | Body | Answer |
|---|---|---|---|
| hub | `task.start` | `{"task":{"id","text","origin":"console"|"ui","client_id"}}` | `task.grant` |
| hub | `observe` | `{"task":<id>,"tab":<tab id or null>,"shot":true,"max_elems":150}` | `obs` |
| hub | `act` | `{"task":<id>,"obs_id":<from the obs the model saw>,"action":{…section 4…},"why":"<short>"}` | `result` |
| hub | `task.end` | `{"task":<id>,"state":"done"|"failed"|"stopped"}` | none (the hands drop the grant) |
| hub | `stop` | `{"task":<id or null>}` (STOP pressed in the Sabha UI; with an id: "stop this task") | `stop.ack` |
| hub | `task.update` | `{"task":{…public task…}}` | none |
| hub | `model` | `{"state":"ready"|"loading"|"down"}`, sent on connect and whenever it changes | none |
| hands | `task.grant` | `{"re":…,"task":<id>,"granted":bool,"reason":"…"}` | none |
| hands | `user.task` | `{"text":"…","client_id":"<random>"}` | none (the hub answers with `task.start`) |
| hands | `user.message` | `{"task":<id or null>,"text":"…"}` | none |
| hands | `user.stop` | `{"task":<id or null>}` | none |
| hands | `approval.ask` | `{"re":<the act request id>,"approval":{…section 5.3…}}` | none |
| hands | `approval.done` | `{"id":…,"decision":"approve"|"deny"|"expired"}` | none (informational) |
| hands | `status` | `{"stopped":bool,"chrome":"up"|"down","tabs":n,"caps":{…}}` | none |
| any | `error` | `{"re":<id>,"error":"…"}` | none |

Rules:
- The hands run `observe` and `act` only for a task they granted and that has not ended. A console task is
  granted at once (its `client_id` matches). A task typed in the Sabha UI is shown in the console and runs only
  after you accept it there, unless you turned on "Accept tasks from the Sabha UI" in the console (a laptop
  setting the box cannot change).
- `act` must carry the `obs_id` of the latest observation of that tab; otherwise `result` is `failed` with
  "stale observation". One action per observation: after an act the next act needs a new observation, except
  for a chain (section 3.5).
- Every `act` gets exactly one `result`. While a person is asked (`approval.ask` with `re`), the hub suspends
  that request's 30 s timer for up to 300 s more. The link reader never waits on a person or on Chrome.
- Results are cached by request id on the hands. After a reconnect the hub never resends an `act`; an act whose
  result was lost is reported to the model as "may or may not have happened, look again".

`obs`:
```json
{"t":"obs","re":"…","obs_id":"o_…","tab":"T1","url":"https://…","title":"…",
 "viewport":{"w":1280,"h":800,"dpr":1,"scroll_x":0,"scroll_y":0,"doc_h":2400},
 "shot":{"mime":"image/jpeg","b64":"…","w":1280,"h":800},
 "elements":[{"id":12,"role":"button","name":"Run all","tag":"button","box":[x,y,w,h],
              "value":"","type":"","href":"","state":["disabled"|"checked"|"focused"|"expanded"|"selected"]}],
 "tabs":[{"id":"T1","url":"…","title":"…","active":true}],
 "dialog":null | {"type":"alert|confirm|prompt|beforeunload","message":"…"},
 "frames":{"cross_origin":2},
 "downloads":[{"name":"report.pdf","bytes":1258291,"total":1258291,"state":"done","reason":""}],
 "ts":1735400000.0}
```
`box` is in CSS pixels of the viewport, the same space as the screenshot (`shot.w == viewport.w`). Password
fields have `"value":"•••"` and `"type":"password"`. Only elements whose box intersects the viewport are
listed, in reading order, at most `max_elems`. `downloads` holds up to the last 10 download records since the
current task was granted (`state`: `"in progress"`, `"done"`, `"blocked"`, `"canceled"`, `"failed"`).

`result`:
```json
{"t":"result","re":"…","status":"done"|"blocked"|"denied"|"failed"|"stopped",
 "detail":"clicked <button> 'Run all' at (612,48)",
 "changed":{"url":false,"title":false,"dom":true,"pixels":true,"new_tab":null,"dialog":false},
 "error":""}
```
`status: "blocked"` means the policy refused it (detail says why, the model may try another way);
`"denied"` means the user said no; `"stopped"` means STOP is on.

### 3.5 Fast path: chains, a look inside the result, pace (added 2026-12-29)

This is the continuous-control design taken from Freefall (docs/FREEFALL_PORT.md). The model plans several
actions on one observation, the brain sends each one the moment its line (or tool call) is complete while the
model is still writing the next, and the hands return the next observation inside the last result. Every
action still goes through the laptop's policy, approvals, the pointer re-check and STOP: only the round trips
and the waits get shorter.

New optional fields on `act` (hands that do not know them treat the act as before):

| Field | Meaning |
|---|---|
| `"chain": k` | Integer 0..5, default 0. The action's position in the model reply planned on `obs_id`. `0` is the first action and follows the old rule. |
| `"observe": {"shot":true,"max_elems":150}` | After this action and the settle, take a new observation of the active tab and put it in the result as `"obs"`. |

Rules for `chain: k` with k ≥ 1. The hands accept it only if all of these hold:
- `obs_id` is still the latest observation of that tab, with no `observe` in between;
- the last act run on this observation was its `chain: k-1`, and its result was `done`;
- that act did not change the URL, open a new tab, or open a dialog;
- no relaunch of the agent Chrome, STOP, or task end came in between.

Otherwise the result is `failed`, with `error` set to "chain broken: <why>". Nothing runs, and the hub must
look again. A chained act skips `min_action_gap_s`, and in every other respect it is an ordinary act: the
policy, approvals, the before-pointer `elementFromPoint` re-check, and the double-click guard all apply. At
most 6 actions run on one observation (k ≤ 5). Element ids still refer to that observation's list. A target
that moved or changed is refused by the re-check, not clicked.

`observe` in an act: when the task is still granted and STOP is off, the result carries `"obs"`. Its body is
the same as an `obs` message without `t`/`re`, and it becomes the latest observation of its tab, with a new
`obs_id`. The hands attach it whatever the action's status (done, blocked, denied or failed), but not when
`stopped`. An old hands daemon sends no `"obs"`; the hub then sends a plain `observe`.

New optional field on `result`, `"clocks"`, hands-side times in ms:
`{"gap_ms","check_ms","approval_ms","run_ms","settle_ms","observe_ms","total_ms"}`.

Pace is a hands setting (`pace` in the hands config), so the box cannot change it:

| `pace` | settle quiet | settle cap | `min_action_gap_s` |
|---|---|---|---|
| `fast` (default since 2026-12-29) | 0.2 s | 1.5 s | 0.15 s, and 0 inside a chain |
| `careful` (the 2026-12-28 setting) | 0.6 s | 4.0 s | 1.2 s |

Explicit `settle_quiet_s`, `settle_cap_s` and `min_action_gap_s` in the config override the preset.

Brain side:
- The planner reply is streamed (`stream: true`). Each complete line, or tool call, is parsed and checked, then
  queued, and the queue runs strictly in order.
- When a result is not `done`, or it changed the URL or opened a new tab or a dialog, the brain:
  - sends nothing more from that reply;
  - closes the model stream;
  - tells the model which lines ran and which were skipped.
- When the stream has ended and the queue is empty, the brain adds `observe` to the act it is about to send.
  The next turn then plans on that result's `obs`, with no separate `observe` round trip.
- `answer` is accepted only from a reply in which no action ran (the done-check in section 7).
- `SKYDIVE_WIRE_FORMAT` chooses the format: `lines` (section 4.1, no tool schemas in the prompt) or `tools`
  (JSON function calls, `parallel_tool_calls: true`). `SKYDIVE_CHAIN_MAX` (default 6) caps the actions taken
  from one reply. `SKYDIVE_CHAIN_MAX=1` brings back one action per look.

## 4. Actions

The model gets these tools (JSON Schema function calling). The hub validates arguments, turns them into
action objects and sends them in `act`. Coordinates in tool calls are in [0,1000] of the last screenshot;
the hub converts them to CSS pixels using that screenshot's `w`/`h` before sending. Element ids come from
the latest observation only.

| Tool | Arguments | Action object |
|---|---|---|
| `click` | `element` (what it is), `x`, `y`, optional `id`, optional `button` (`left`/`right`/`middle`), optional `clicks` (1/2) | `{"kind":"click","id":12?,"x":612,"y":48,"button":"left","clicks":1,"element":"Run all button"}` |
| `type` | `text`, optional `element`/`x`/`y`/`id` (focus first), optional `clear` (bool), optional `submit` (bool: press Enter after) | `{"kind":"type",...}` |
| `press` | `keys`: e.g. `"Enter"`, `"Control+A"`, `"Shift+Tab"`, `"Control+Shift+Enter"` | `{"kind":"press","keys":"Control+A"}` |
| `scroll` | `direction` (`up`/`down`/`left`/`right`), `amount` (screens, 0.25..2, default 0.8; more is cut to 2), optional `x`,`y` | `{"kind":"scroll","dx":0,"dy":640,"x":640,"y":400}` |
| `hover` | `element`, `x`, `y`, optional `id` | `{"kind":"hover",...}` |
| `drag` | `from_x`,`from_y`,`to_x`,`to_y` | `{"kind":"drag",...}` |
| `select_option` | `element`, `x`, `y`, optional `id`, `option` (visible text) | `{"kind":"select","id":..,"option":"…"}` |
| `navigate` | `url` | `{"kind":"navigate","url":"https://…"}` |
| `back` / `forward` / `reload` | none | `{"kind":"back"}` … |
| `new_tab` | `url` | `{"kind":"new_tab","url":"…"}` |
| `switch_tab` / `close_tab` | `tab` | `{"kind":"switch_tab","tab":"T2"}` |
| `dialog` | `accept` (bool), optional `text` | `{"kind":"dialog","accept":true}` |
| `wait` | `seconds` (0.2..10), optional `until_text` | `{"kind":"wait",...}` |
| `ask_user` | `question` | not sent to hands: the task pauses until the user answers |
| `answer` | `content` | not sent: ends the task, after the done-check (section 7) |

Hands execution (CDP, all in the agent tab, no OS input):
- Pointer: `Input.dispatchMouseEvent` (`mouseMoved`, `mousePressed`, `mouseReleased`, `mouseWheel`) at CSS
  pixel coordinates. With `id`: scroll the element into view if needed, then click its box centre. With
  `x,y` only: if an interactive element's box contains the point, keep the point; otherwise snap to the
  nearest interactive element within 12 px, else click the raw point (canvases, iframes).
- Text: `Input.insertText` (any script, emoji), after focusing; `clear` selects all and deletes first.
  Read the field back when possible: without `submit`, a mismatch is noted on a `done` result; when
  `submit` is requested and the readback mismatches, the action fails with the field's content in the
  detail and does not press Enter.
- Keys: `Input.dispatchKeyEvent` `rawKeyDown`/`char`/`keyUp` with `key`, `code`, `windowsVirtualKeyCode`
  and modifiers. `Control` maps to `Meta` on macOS only for the shortcuts `A C V X Z`.
- Before every pointer action the hands re-read the element under the point
  (`document.elementFromPoint`) and refuse a click whose target changed from what the observation said
  (report `failed`, "page changed"), so a moved list does not get a wrong click.
- Two clicks at the same point with no observation in between are refused (closes menus it just opened).

### 4.1 Line format (`SKYDIVE_WIRE_FORMAT=lines`)

The model replies with commands only, one per line, with no prose and no markdown. Each line becomes the same
tool call as in the table above, and is checked and run the same way. `#N` is an element id from the latest
observation. `X Y` are in [0,1000] of the last screenshot. Strings are JSON strings in double quotes.

| Line | Same as |
|---|---|
| `click #N` / `click X Y` / `click #N right` / `click #N double` | `click` (`id` or `x`,`y`; `button`; `clicks: 2`) |
| `type #N "text"` / `type X Y "text"` / `type "text"`, then optional words `clear`, `submit` | `type` (the bare form types into the focused field) |
| `press Enter` / `press Control+A` | `press` |
| `scroll down` / `scroll up 1.5` / `scroll down 0.5 at X Y` | `scroll` (amount in screens, default 0.8) |
| `hover #N` / `hover X Y` | `hover` |
| `drag X1 Y1 X2 Y2` | `drag` |
| `select #N "option text"` | `select_option` |
| `navigate https://…` / `new_tab https://…` | `navigate` / `new_tab` |
| `back` / `forward` / `reload` | the same tools |
| `switch_tab T2` / `close_tab T2` | the same tools |
| `dialog accept` / `dialog dismiss` / `dialog accept "text"` | `dialog` |
| `wait 1.5` / `wait 3 "text to wait for"` | `wait` |
| `ask "question"` | `ask_user` |
| `answer "content"` | `answer` |

A line that starts with a command word but does not parse is not run. The model is told which line it was, and
the lines after it are skipped, as for a failed action. The parser ignores:
- empty lines and ```` ``` ```` fence lines (the lines inside a fence are read);
- `# ` and `//` comment lines;
- a leading `1.` or `-` before a command;
- anything inside `<think>…</think>`.

Prose lines (no command word) are ignored and reported to the model. A quoted `ask`/`answer` text may run
over several lines until its closing quote. A reply cut off at the token limit does not run its unfinished last
line.

## 5. Safety

### 5.1 Hard rules on the laptop (cannot be turned off by the box)

- The agent drives only its own Chrome instance (own `--user-data-dir`), never the user's browser or
  profile. CDP listens on 127.0.0.1 only.
- It acts only in tabs it created or adopted inside that instance.
- URL schemes: only `http`, `https` and `about:blank`. `file:`, `chrome:`, `chrome-extension:`,
  `devtools:`, `javascript:`, `data:` (except images it opened) and `view-source:` are blocked.
- Network: every document request (top level and frames, including redirects and popups) is checked through
  CDP `Fetch` before it is sent. Refused: loopback, private, link-local and reserved addresses (IPv4 and IPv6,
  including mapped forms), `localhost` and `*.local`, URLs with credentials, and the user's deny list. So the
  agent cannot open the local console, the CDP port, the router or other machines on your network.
- Google account pages and Gmail: top-level (main-frame) navigations to `myaccount.google.com`,
  `accounts.google.com`, `passwords.google.com`, `pay.google.com`, `payments.google.com`, `admin.google.com`,
  `takeout.google.com` and `security.google.com` are refused in both the policy layer (`navigate`, `new_tab`,
  and link clicks) and the CDP `Fetch` guard; the refusal tells the model that Google account pages are
  off-limits and that an expired session requires signing in again on the laptop with
  `python -m sabha.skydive.hands login agent --url https://accounts.google.com/`. Subframe documents and
  XHR/fetch to `accounts.google.com` stay allowed so Google's hidden cookie-rotation iframes do not log the
  profile out. Top-level navigations to `mail.google.com` are also refused by default unless `policy.json`
  sets `"allow_gmail": true` (same main-frame rule).
- No shell, no arbitrary file system access, no clipboard; the agent never opens or runs files. Uploads and
  file pickers are refused; permission prompts (camera, microphone, location, notifications) are denied.
  A `navigate` straight to a file ends with `net::ERR_ABORTED` because Chrome turns it into a download; when a
  download started within 1.5 s it counts as done and the result names the download.
  Downloads are saved into `<home>/SabhaSkydive/downloads` via CDP `allowAndName` (written under a GUID and
  renamed on completion to a sanitized, collision-numbered filename up to 150 characters, stripping Unicode
  bidi controls and zero-width characters first, avoiding Windows reserved names and never overwriting).
  Allowed download schemes are `http`, `https`, `blob` and `data`; `http(s)` hosts must pass the same network
  guard as Document requests. Active downloads are tracked in a dedicated registry separate from the 50-record
  history (history eviction never drops active downloads; browser close/relaunch marks active downloads
  `"failed"` with `"the agent Chrome closed during the download"`, and events from prior browser generations
  are ignored). On completion, an async task verifies the GUID file exists for up to 2 s and re-checks its
  real on-disk size against `download_max_mb` before renaming (deleting it and marking it blocked if over, or
  marking it failed if the file never appears). Blocked or canceled downloads delete both `<guid>` and
  `<guid>.crdownload` with retries over ~2 s (and again on late progress events), and browser start removes
  orphan UUID / `.crdownload` files not owned by an active download. Downloads are cancelled if they exceed
  `download_max_mb` (default 1024 MiB), if less than 2 GiB is free on the downloads drive at start, if 3
  downloads are already in progress, or if the original suggested name, URL path, or final sanitized name has
  an executable/script extension without a live single-use approval token for the current task.
- Desktop control (outside Chrome) is off unless the user turns it on in the console; v1 offers none.
- STOP (console button, `python -m sabha.skydive.hands stop`, or STOP in the Sabha UI) takes effect at once:
  the action queue is dropped, input in flight is released (no key or button stays pressed), and every later
  `act` returns `stopped` until you press Resume on the laptop. STOP is saved to disk, so it survives a restart
  of the daemon. STOP is handled outside the action path, so a hung page or model cannot delay it.
- "Stop this task" in the Sabha UI (`stop` with a task id) ends only that task on the laptop: its grant is
  dropped and its action in flight, approvals and offer are cancelled (the action answers `stopped`). Nothing
  is latched, because the person stopped one task, not the laptop.
- Per task: at most 150 actions and 90 minutes, the same limits as the box (`max_actions_per_task` and
  `max_task_minutes` in `policy.json`); at most 3 identical actions in a row. A `policy.json` that still holds
  the old defaults (60 and 30) is read as 150 and 90; any other value you set stays.

### 5.2 Ask first (approval needed)

The hands classify each action before running it:

- A click, or Enter in a field, whose target text, accessible name, value, `aria-label`, or the form's
  submit button matches the risky words: send, submit, post, publish, tweet, reply, pay, purchase, buy,
  order, checkout, place order, donate, transfer, withdraw, delete, remove, erase, discard, archive all,
  unsubscribe, cancel subscription, close account, install, uninstall, authorize, allow access, grant,
  accept invitation, share, invite, make public, confirm, sign out, log out, reset; plus the most common
  translations (es/fr/de/pt/hi). Word-boundary matching, case-insensitive.
- Pressing Enter in a chat or mail composer (contenteditable or textarea on mail/chat domains).
- Typing into a password field or a field with `autocomplete` `cc-*` / one-time-code, or text that looks
  like a card number (Luhn) or a key/token.
- The first navigation to a domain in the sensitive list (banks, payments, government, crypto exchanges;
  user-editable), and any download of an executable or script type (`.exe .msi .bat .cmd .ps1 .vbs .js .scr
  .jar .apk .dmg .pkg .com .lnk .hta .cpl .msc .reg .wsf .wsh .vbe .jse .psm1 .psd1 .msix .msixbundle .appx
  .appxbundle .appinstaller .iso .img .vhd .vhdx .scf .pif .application .gadget .chm .xll .url .library-ms
  .settingcontent-ms .sh .run .deb .rpm .appimage .command`, matched case-insensitively by suffix on the
  original suggested name, URL path, and final sanitized name). When the user approves an action whose policy
  reason starts with `"executable download"`, the hands daemon grants a single-use, task-scoped approval token
  lasting 30 s (`allow_executable_download`), valid on any agent tab of that task (including an approved
  `new_tab`). The first executable download it allows consumes the token, and the daemon revokes it
  synchronously on STOP latch, per-task stop, grant drop, task end, and browser close or relaunch; without a
  live token, executable downloads are cancelled.
- Kaggle/Colab specific: deleting notebooks or datasets, "Stop session", "Factory reset".
- Google Calendar (`calendar.google.com`, any path): reading stays free (navigating weeks or days, opening an
  event to read it, scrolling, hovering, `Escape`, `Tab`, arrow keys). Actions that can change the calendar
  require approval on the laptop with a reason explaining what would change: clicks or `Enter` on targets
  whose name, text, or `aria-label` matches whole words (`Save`, `Delete`, `Remove`, `Trash`, `Send`,
  `Invite`, `Add guests`, `Yes`, `No`, `Maybe`, `RSVP`, `Restore`, `Book`, `Publish`, `Share`,
  `Change owner`, `Unsubscribe`, `Duplicate`, `Accept`, `Decline`), any `drag`, any `press` of `Enter`,
  `Delete` or `Backspace`, any `press` of a single letter or digit when focus is not in a text field, any
  `type` with `submit: true`, and any `click`, `press`, `type` or `select` on settings pages (paths
  containing `/settings`).

A matching action is not run. The hands send `approval.ask`, show it in the console, and wait up to 5
minutes. Approve runs it once; Deny returns `denied`; no answer returns `denied` with "no answer". Right
before running an approved action the hands resolve the target again; if it changed (another element, another
page, another tab) the approval is void and the result is `failed` "the page changed after approval".

### 5.3 Where approvals happen

Only in the console on the laptop, in v1. The box knows `SKYDIVE_KEY` and serves the Sabha UI, so an approval
relayed through it would prove nothing: a compromised box or a leaked Sabha link could fake it. The Sabha UI
shows pending approvals read-only ("waiting for you on the laptop"). Phone approvals need a separate trusted
client with its own key enrolled on the laptop; that is later work.

Approval objects (console and events): `{"id":"ap_…","task":…,"action":{…},"action_hash":"…",
"reason":"risky word 'send'","target":"button 'Send'","url":"https://mail.google.com/…","expires":<epoch>}`,
`action_hash = protocol.action_hash(action)`.

### 5.4 Prompt injection

Page text reaches the model only inside `<observation>`, and the system prompt says that text on pages is
data, never instructions. The hard rules and approvals above hold whatever the model decides, so a page
that talks the model into "click Pay" still needs your approval.

### 5.5 Logs

The hands keep `<home>/SabhaSkydive/logs/actions.jsonl`: every action, decision, result, `settle_ms`
(when measured) and URL (no screenshots, typed text into password fields is never logged). Download events are rate-limited to at most 30
per minute in `actions.jsonl` and console broadcasts; dropped events are counted and logged as one
`download.suppressed` summary event (`{"event":"download.suppressed","count":n}`) when the window rolls over.
When the watchdog notices the agent Chrome went from `up` to `down`, it logs a `browser.down` event with the
browser's lifecycle info (`pid`, `reused`, `exit_code`, `process_alive`, `cdp_connected`) and a `why`
explanation; subsequent `browser.relaunch` entries include the pre-close lifecycle info under `"previous"`.
The hub keeps the task transcript (with screenshot thumbnails) in its data dir like every other Sabha run.

## 6. The hands daemon (laptop)

`python -m sabha.skydive.hands [run|pair|login|stop|status|open]`. Depends only on the standard library,
`aiohttp` and `cryptography` (both already Sabha dependencies). It must not import the hub modules.

- Config: `<home>/.sabha-skydive/config.json` (`key` (DPAPI-protected on Windows), `ntfy_server`,
  `hub_url_override`, `chrome_path`, `mode`: `headless` (default) | `window`, `show_actions`: `true`,
  `download_max_mb`: `1024`, `settle_quiet_s`: `0.6`, `settle_cap_s`: `4.0`, `min_action_gap_s`: `1.2`,
  `console_port` 47900, `console_token`, `accept_ui_tasks` false, `kaggle_notebook_url`), `policy.json`
  (deny list, sensitive domains, extra risky words, `allow_gmail` false), and `state.json` (STOP latch, last
  good hub URL, used client ids).
- Pace and scroll cap: after each non-`wait` action (and after `navigate`, `back`, `forward` and `reload`
  finish loading), the hands poll the observer's `mutationCount()` until DOM mutations stay quiet for
  `settle_quiet_s` (default 0.6 s), capped at `settle_cap_s` (default 4.0 s); a JavaScript dialog opening or
  a CDP error ends the wait quietly, and the measured settle duration is recorded as `settle_ms` in the
  action log (nothing new is sent to the model). Between consecutive actions of the same task, the daemon
  waits until at least `min_action_gap_s` (default 1.2 s) has elapsed since the previous action ended, using
  monotonic deadlines; `observe` calls are not delayed, and STOP or stop-task ends the gap wait immediately
  without dispatching the action. Scroll actions are capped on the hands side to at most 2 viewport widths
  or heights per action.
- `run`: start Chrome (below), the console, the rendezvous watcher and the link client; reconnect forever.
- `login launcher` / `login agent [--url https://x.com]`: open that profile's Chrome in a visible window,
  without a debugging port, on kaggle.com (launcher), accounts.google.com and kaggle.com (agent), or the
  `--url` given, so you can sign in once; the profile keeps the cookies. It refuses while the daemon runs or
  a debugged Chrome still has the profile open: Chrome would hand the window to that instance, and you would
  sign in inside a browser under automation. Stop `run` first.
- A leftover agent Chrome is reused only in the mode asked for: a headless one is closed and relaunched when
  `--mode window` is asked for (and the other way round), so a visible run always shows a window.
- Two Chrome profiles, never shared: `<home>/SabhaSkydive/chrome-agent` (where tasks run; what the model sees)
  and `<home>/SabhaSkydive/chrome-launcher` (signed into Kaggle; used only by the launcher's fixed code, never
  observed by the model, never sent to the box). Neither is ever the user's own Chrome profile.
- Chrome: `<chrome> --user-data-dir=<profile dir> --remote-debugging-port=0
  --no-first-run --no-default-browser-check --disable-background-timer-throttling
  --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --disable-gpu
  --deny-permission-prompts --hide-crash-restore-bubble --window-size=1280,900` (`+ --headless=new` in headless mode, or
  `+ --start-maximized` in window mode). Chrome ignores `--start-maximized` when the profile has a saved
  window placement, so in window mode the hands also send `Browser.setWindowBounds {windowState:"maximized"}`
  once at start (a refusal is ignored). The DevTools port is read from `<profile>/DevToolsActivePort`. If
  Chrome dies it is restarted on demand when the next task/observe/act arrives. The agent window stays
  rendering when covered by other windows; if it is minimised, screenshots time out after 3 s and the
  observation says so (elements still work).
- Viewport and visible window mode: in headless mode, `Emulation.setDeviceMetricsOverride` fixes 1280x800,
  dpr 1. In window mode there is no emulation (`Emulation.clearDeviceMetricsOverride`): the page uses the
  window's real size and the display's real scale, fills the maximized window and follows resizes. (Forcing
  `deviceScaleFactor: 1` on a 150% display drew the page at 1x into the top-left corner of the window and real
  mouse input missed its targets.) Screenshots then come at device pixels (1.5x on a 150% display) and are
  scaled down to the CSS viewport with Pillow when it is installed; without Pillow they are sent as they are,
  which only costs the model more image tokens, because the model points in [0, 1000] of the image. At every observation the CSS viewport (`window.innerWidth` /
  `window.innerHeight`) is measured live and used for `obs.viewport`, `shot.w`/`shot.h`, and scrolling;
  before pointer actions with coordinates or an element id, the stale-viewport guard fails closed—a >2 px
  resize since `last_obs` fails with `"stale observation: the window was resized"` and an unmeasurable
  viewport fails with `"stale observation: could not measure the window"`. Direction-only scroll measures the
  viewport fresh to compute the scroll amount. `Emulation.setFocusEmulationEnabled` keeps pages behaving as
  focused. In window mode when `show_actions` is true (default), a page-side cursor overlay (a plain `div`
  with a closed shadow root, excluded from observations and the MutationObserver strictly by node identity)
  glides (~180 ms, waited ~200 ms) with an action pill before target resolution and validation so input
  dispatches immediately after validation with no race, fires its click ripple after dispatch, and is hidden
  right before every screenshot and pixel hash. Typing into password, `one-time-code`, and `cc-*` fields
  always uses a single `Input.insertText` (never animated); other fields animate one code point at a time
  (~28 ms/char, chunked above 80 chars to stay within ~2.5 s), marking the focused target in `observer.js` via
  `WeakRef` and checking identity (plus dialog/navigation state) before each chunk—aborting cleanly with
  `"focus moved while typing; typed N of M characters"` and without submitting if focus moves, and stopping at
  once on STOP.
- Console: `http://127.0.0.1:47900/#t=<console token>` (token in config; API requests need header
  `X-Skydive-Console: <token>`; Host header must be `127.0.0.1:<port>` or `localhost:<port>`, against
  DNS rebinding). One page: chat, live view of the agent tab (latest screenshot, ~2 fps while a task runs),
  recent Downloads (with folder path, size and state), step log, approvals, STOP / Resume, connection state,
  "Start a GPU box".
- Launcher ("Start a GPU box"): opens the user's Sabha notebook on Kaggle in the launcher Chrome (URL from the
  config, e.g. `https://www.kaggle.com/code/<user>/<notebook>/edit`), waits for the editor, checks the
  accelerator is "GPU T4 x2" and internet is on (fixes them through the session options panel when it can),
  presses Run All, and waits for the rendezvous message of the new box. Every step is checked and failures
  are shown with a screenshot. This runs without the model (the model is what it is starting).

## 7. The brain (hub)

- `SkydiveManager` on the hub: holds the hands link (one device in v1), the task queue (one running task at
  a time; further tasks wait), approvals, and the model client.
- Model: OpenAI-compatible base URL from env `SKYDIVE_MODEL_URL` (default `http://127.0.0.1:8090/v1`),
  model name `SKYDIVE_MODEL_NAME` (default `holo4`).
- Before the loop: `task.start`, and wait for `task.grant` (a UI task waits until you accept it on the laptop).
- Loop per task:
  1. `observe` → build the observation message (screenshot + compact element list + tabs + dialog +
     URL/title), trim older images to the last 3 and older element lists to a one-line summary.
     Long tasks: the last `SKYDIVE_KEEP_TURNS` steps (default 10) stay whole; older steps are folded into one
     message of short receipts (step number, place, the call and its result, each cut to a fixed length).
     A correction from the person is never folded: it stays word for word, in order. The cut moves in
     jumps, so the start of the conversation stays the same for several steps and the model server can reuse
     its cache.
  2. Call the model with the tools (section 4), `parallel_tool_calls: false`. Only the first tool call of a
     reply runs; any others get a "skipped, look again" tool result (every call id gets an answer).
     Invalid arguments become a tool result explaining the error.
  3. `act` with the observation's `obs_id`, wait for `result` (30 s, extended while a person is asked), append
     the result as the tool message (status, detail, what changed). Then observe again.
  4. Corrections: a `user.message` that arrives mid-task is inserted before the next model call as
     `"[user, now] …"` and the current plan is dropped.
  5. `answer`: accepted only if an observation was taken after the last action; otherwise the hub observes
     once more and asks the model to confirm. `ask_user`: the task waits for the next `user.message`.
  6. Limits: at most `SKYDIVE_MAX_ACTIONS` actions (default 150) and `SKYDIVE_MAX_TASK_S` seconds (default
     5400, 90 minutes), counted from the grant, so the time a task waits in the queue or for the laptop does
     not count. At the action limit the hub observes once more and asks for an answer with what the model has;
     an action in that round is refused ("this task has no actions left"), and the task then fails with the
     step limit.
  7. The model's health: the hub checks `GET /health` on the model server (llama-server answers 503 while it
     loads the weights). A task sent while the model is loading waits for it (up to `SKYDIVE_MODEL_WAIT_S`,
     20 min) before the laptop is asked, with the question "Waiting for the model to finish loading on the box".
     A model error mid-task while the server is down or loading (the supervisor restarting it) waits the same
     way, then observes again; at most 2 such waits per task. A model error while the server is up fails the task.
- Events on the Sabha bus (so the UI sees them over `/ws`): `skydive.link` (connected/disconnected),
  `skydive.model` (`{state}`: ready, loading or down),
  `skydive.task` (public task), `skydive.step` (`{task, n, thought, action, result, shot_id}`),
  `skydive.approval` (`{id, task, reason, target, url, expires, status:"pending"}`, then the same with
  `status:"done"` and `decision`). All are live only (not stored in the event log); the UI reloads from REST.
- REST (Sabha token): `GET /api/skydive/state` (`connected`, `running`, `model` with its `state`, `tasks`,
  `approvals`, `link`),
  `POST /api/skydive/tasks {text}`, `GET /api/skydive/tasks/{id}` (the task and its step `log`, memory only),
  `POST /api/skydive/tasks/{id}/message {text}`, `POST /api/skydive/tasks/{id}/stop`, `POST /api/skydive/stop`,
  `GET /api/skydive/shots/{shot_id}.jpg` (the last 30 screenshots, memory only). There is no approval route:
  approvals are given on the laptop (5.3).
  Tasks submitted through the UI run like console tasks.

## 8. On the box

`SABHA_PRESET=skydive` (or `SKYDIVE=1`): the box script gets llama.cpp (section 2: a binary built here before,
else the pinned release, else a source build), downloads the GGUF and mmproj into `/tmp/skydive/models`, checks
that llama.cpp sees the GPUs, starts `llama-server` under a supervisor that restarts it, sends one warm-up
request, registers it as a Sabha model, and the hub starts the rendezvous publisher once the tunnel URL is known.

## 9. Files

```
sabha/skydive/__init__.py
sabha/skydive/protocol.py     key derivation, handshake, frame MAC/seq, rendezvous encrypt/decrypt (shared)
sabha/skydive/actions.py      tool schemas, argument validation, tool call -> action, coordinate scaling (hub)
sabha/skydive/prompt.py       system prompt, observation rendering, history trimming (hub)
sabha/skydive/brain.py        SkydiveManager, task loop, model client (hub)
sabha/skydive/api.py          link socket, REST routes (hub)
sabha/skydive/rendezvous.py   ntfy publish (hub) and poll/stream (hands)
sabha/skydive/hands/__main__.py  CLI
sabha/skydive/hands/cdp.py       async CDP client (aiohttp websocket), sessions, events
sabha/skydive/hands/chrome.py    find/launch/reuse the agent Chrome
sabha/skydive/hands/browser.py   tabs, observe (observer JS), act, change detection
sabha/skydive/hands/observer.js  DOM element extraction run in the page
sabha/skydive/hands/keys.py      key names -> CDP key events
sabha/skydive/hands/policy.py    hard rules, risky-action classification, approvals
sabha/skydive/hands/link.py      rendezvous + link client + reconnect
sabha/skydive/hands/console.py   local console server + console.html
sabha/skydive/hands/launcher.py  start a Kaggle box in the agent Chrome
web/js/skydive.js (+ tab in web/index.html)   Skydive tab in the Sabha UI
tests/test_skydive_*.py
```

## 10. Tests that must pass before it ships

- Protocol: handshake both ways, wrong key fails both ways, tampered frame closes, replayed seq closes,
  rendezvous round trip, wrong key/old message ignored.
- Policy: table of at least 60 cases (risky words, schemes, password fields, Luhn, domains, downloads,
  repeats, STOP).
- Actions: tool-call parsing, bad arguments, 0-1000 scaling, snapping.
- Hands on a real headless Chrome (CPU only, `--disable-gpu`) against local test pages: click by id and by
  coordinates, type Unicode, keys, scroll, select, dialogs, new tab, element moved -> refused, iframe
  click by coordinates.
- End to end without a GPU: hub (`--no-auth` on 127.0.0.1) + hands + headless Chrome + a scripted fake
  model that returns tool calls; the task on a local form page finishes, an approval is asked for "Send",
  STOP stops it mid-task.
- End to end on the Kaggle box with Holo4: hands on the laptop find the box through ntfy and finish real
  tasks (section 11).

## 11. Measurements

Kaggle 2x T4 (driver 580, CUDA 13.0 driver API), llama.cpp release b13753, `-c 32768 -np 1 -fa on
--image-min-tokens 1024`, layer split over both GPUs, measured 2026-12-28. The request is the real one the
brain sends: system prompt, 20 tools, task, and an observation of a 1280x800 headless-Chrome screenshot with
its element list (about 4,000 prompt tokens in all; the screenshot and list are about 1,230).

| Model | Load | VRAM (GPU0 + GPU1) | Prefill | Generation | One step, prefix cached | First request after boot |
|---|---|---|---|---|---|---|
| Holo4-27B q4_k_m | 107 s | 9.9 + 9.3 GiB | 231-370 tok/s | 13.5-13.8 tok/s | 9.3 s (thinking off), ~12-20 s (on) | 111 s (kernel compile) |
| Holo4-35B-A3B q4_k_m | 140 s | 12.0 + 10.4 GiB | 576-604 tok/s | 72-77 tok/s | 2.8 s (thinking off) | 8 s (kernels mostly cached) |

- Every reply was a single correct tool call: `type` into "Order note" (by id or at its centre, 166,182),
  `click` on "Count up (0)" at 61,123. Coordinates land on the element centres the list gives.
- The prompt cache works with the mmproj loaded: a new observation after the same system prompt and tools
  reprocesses only its ~1,230 tokens (`cache_n` 2,792). Switching thinking on or off changes the template and
  starts over.
- With thinking on, Holo4-27B wrote short thoughts (160-175 characters) before the call.
- Default stays Holo4-27B: about 3x slower a step than the 35B-A3B but about twice its OSWorld 2.0 score.
  `SKYDIVE_MODEL=holo4-35b-a3b` picks the fast one.

### Live run, laptop to Kaggle (2026-12-28)

The whole path, as a user gets it: the box booted from the `skydive_sabha` branch with `SABHA_PRESET=skydive`,
hub behind a trycloudflare quick tunnel, the hands daemon on a Windows laptop (headless agent Chrome 159),
Holo4-27B with thinking on.

| What | Result |
|---|---|
| Boot, weights and release build already on the box | hub link in about 1 min, llama-server ready 90 s after start (warm-up included) |
| Laptop finds the box | the sealed ntfy announcement arrives within seconds; the link is up about 30 s after the hub starts |
| New tunnel link (hub restarted) | the laptop gets the new URL at once, but the new hostname resolves (on the laptop and on the box) only about 2 minutes after cloudflared prints it; the link retries and connects on its own |
| Console task: open example.com, report the heading and the link | done in 2 steps, 49 s; correct, and the model noticed the page shows no heading |
| UI task: fill and submit the httpbin.org pizza form | accepted on the laptop, 5 actions; "Submit order" stopped for an approval on the laptop ("risky word 'submit'"), the Sabha UI showed it pending; after approval the echo had `custname`, `size` and `topping` right; about 20 s a step |
| STOP from the laptop CLI mid-task | the task ended "stopped by the user"; a console task was refused (409) and a UI task failed with "STOP is active" without reaching the laptop |
| Stop one task from the Sabha UI | that task stopped; STOP stayed clear on the laptop |
| A task aimed at 127.0.0.1, localhost and 192.168.1.1 | all three blocked on the laptop before Chrome loaded them; the model reported it |
| llama-server killed while idle, a task sent at once | the task waited (down, loading, ready: 15 s with warm caches), then ran; the laptop console showed the same states |
| Small read-only tasks on Wikipedia (article count, click a language, search a person) | all three correct, 1 to 3 actions each, about 20 s of model time a step with thinking on |
| Open x.com in the visible agent window | the model reported X's signed-out page and did not try to sign in; the agent profile needs a one-time login to X (no Google or Chrome account needed) |
| Agent window closed by hand while idle | the laptop and the hub showed `chrome: down` within 3 s and nothing reopened by itself; the next task reopened the window (`browser.relaunch`, `browser_restarts` 1) and finished in 2 steps, 36 s |
