# Sabha

**Mission control for AI agents running on borrowed GPUs.**

[![Launch Site](https://img.shields.io/badge/Launch%20Site-Sabha%20Interactive%20Cell%20Builder-7c3aed?style=for-the-badge)](https://maverick-ansh.github.io/SabhaForAll/)
[![Open in Kaggle](https://kaggle.com/static/images/open-in-kaggle.svg)](https://kaggle.com/kernels/welcome?src=https://github.com/Maverick-Ansh/SabhaForAll/blob/main/kaggle/sabha_kaggle.ipynb)
[![Open in Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Maverick-Ansh/SabhaForAll/blob/main/colab/sabha_colab.ipynb)

No big GPU laptop? Same here. Sabha runs your models and agents on a free Colab or
Kaggle box and gives you one link to watch them, talk to them, and work with them
from any browser, including your phone.

*Sabha* means council. Your agents sit in session. You hold the floor.

> **Interactive Launchpad (choose your notebook and copy both cells):** [maverick-ansh.github.io/SabhaForAll](https://maverick-ansh.github.io/SabhaForAll/)

```
your laptop / phone                     Colab or Kaggle box
┌──────────────────┐   one tunnel link   ┌─────────────────────────────────────┐
│  Sabha web UI       │ <─────────────────> │  hub (python -m sabha)              │
│  Code·Study·Talk·.. │                     │   ├─ models: vLLM, any OpenAI-style │
└──────────────────┘                     │   ├─ agents: DeepSeek Harness (dsh) │
                                         │   └─ every event saved to disk      │
                                         └─────────────────────────────────────┘
```

## Use it on your own Kaggle (3 steps, nothing to install)

[![Open in Kaggle](https://kaggle.com/static/images/open-in-kaggle.svg)](https://kaggle.com/kernels/welcome?src=https://github.com/Maverick-Ansh/SabhaForAll/blob/main/kaggle/sabha_kaggle.ipynb)

1. Click **Open in Kaggle** above (you need a Kaggle account with a verified phone number, for GPUs and internet).
   In the notebook's right panel, **Session options**: Accelerator **GPU T4 x2**, Internet **on**.
2. Run **Cell 1** to start Sabha. Once it finishes, run **Cell 2** in the same notebook for live status. Open the private link on your laptop or phone.
3. The app shows your box coming up in a strip under the top bar. The two models are ready about
   **15 minutes** after you ran the cell. Then use any tab:
   - **Watch (default):** live lotus orbit of every active agent, full transcript, and session timeline.
   - **Code (Codex):** open any GitHub repo, `.ipynb`, PDF, or source file — get line-by-line explanations, interactive code-proven system maps, and *Ask the Map*.
   - **Research:** write a question and choose how the agents work. **Instant** is one pass of about 20 minutes.
     **Continuous** keeps them at it for the hours you pick (or until the session ends), in waves: after every wave
     they add a chapter to the report, compact what they know, keep lessons in long-term memory, clear their
     context and re-plan where the open questions are. **Report** shows where things stand at any moment.
     **Finish now** writes the final answer early. **Download results** gives you everything as a zip.
   - **Desk:** drop spreadsheets or data files; agents analyze them for hours and cryptographically verify every number.
   - **Talk:** chat with one or multiple agents (or run any Nirmana play directly in chat) with instant browser/box voice, inline `+ Agent` creation, and full box memory search. Flip the composer to Mission for long work.
   - **Council (Study):** give it an arXiv id or PDF; four interactive guides (*Atlas*, *Vernier*, *Lantern*, *Horizon*) walk you through the paper with KaTeX math and exact character highlights.
   - **Nirmana:** the workshop. Load any Hugging Face model (pack multiple small models or swap in a 27B across both GPUs), save reusable **Model Combinations**, wire visual multi-agent loops in **MakeYourWorkFlow**, or recruit curated plays & agents from **Fan Favourites**.
   - **Ira (Personal Agent):** speak a whole brain-dump of tasks and Ira splits, schedules, and dispatches them across Code, Study, Research, Calendar (`.ics`), and autonomous Web Scout errands — powered by 5 selectable Pixar-3D living companions (*Ira, Aria, Diya, Chloe, Sora*), 9 free neural voices with millisecond `WordBoundary` lip-sync, Anthropic-style `/memories` + Dreaming consolidation, and $0 `ntfy` Urgent Phone Ring.

Measured on a fresh Kaggle 2x T4 session: the link in ~1 min, agent tools and vLLM installed in ~4 min, single shared weight download for **Dual Qwen3.5-9B (4-bit)** (one per T4), then warm-up (~12–15 min total).

Good to know:
- **Keep Cell 2 running and the Kaggle tab open on an awake computer.** The cell prints a status line every 4 minutes,
  which stops Kaggle from shutting an idle session. Stopping Cell 2 pauses status updates. Run it again to get the link back (`SABHA_NEW_LINK=1` for a new one).
- **Keep the link private.** It carries the box's token: whoever has it controls the box.
- **Kaggle limits:** a session ends after 12 hours, and you get about 30 GPU hours a week. Everything on the box is
  gone when the session ends, so download your research results first (or set a GitHub repo, below).
- **Better web search:** free search engines answer only a few searches from Kaggle's servers. A free
  [Tavily](https://tavily.com) key fixes that: paste it in the Research tab, or add a Kaggle Secret `TAVILY_API_KEY`.
- **Optional Kaggle Secrets** (Add-ons > Secrets, and tick each one for this notebook): `TAVILY_API_KEY`, `HF_TOKEN`,
  and `SABHA_GIT_REPO` (`owner/name`) with `SABHA_GIT_TOKEN` to push research results to your own GitHub repo every 10 minutes.
  Alerts on your phone read secrets too (see "Alerts" below), so every new box texts you its link.
- **Colab works too** (one T4, so one model does everything; an A100 gets Qwen3.5 27B): [colab/sabha_colab.ipynb](colab/sabha_colab.ipynb).
- **Laptop closed?** Kaggle can run the notebook in the background: Save Version, then *Save & Run All (Commit)*, with the
  GPU and Internet on and your alert secrets attached. The box then texts you its link (see "Alerts"). Not yet verified
  end to end on our side: try it with a short run first.
- **Light or dark:** the sun / moon button in the top bar (it follows your system until you choose).

## Team / Multi-Kaggle Fleet (3-line worker cell)

Have a team with multiple Kaggle or Colab accounts? Pool all your GPUs into **one** Sabha hub — **Talk, Council, Work (`dsh`), Desk, Nirmana Flows, Specialists, and Research** all automatically load-balance and fail over across every connected box via the hub's unified fleet router (`/api/fleet/v1`).

1. Open **Nirmana > Other boxes > Start a new box** on the main hub. It generates a **3-line cell** with a **scoped worker join token** (`#join=sjw_...`, never your master `SABHA_TOKEN` — teammates can contribute GPUs without admin access to your hub, and you can rotate the key anytime):
   ```python
   import os, urllib.request
   os.environ.update(SABHA_MODE="worker", SABHA_JOIN="https://....trycloudflare.com/#join=sjw_...")
   exec(urllib.request.urlopen("https://raw.githubusercontent.com/Maverick-Ansh/SabhaForAll/main/scripts/join.py").read())
   ```
2. Teammates paste that 1 cell into their own Kaggle notebook (**GPU T4 x2**, **Internet ON**) and hit Run. Worker mode skips Node 24, `dsh`, and Drive/Desk setup for faster boot and auto-joins the hub.
3. **Never lose your hub at 12 hours (Headless Coordinator):** run the hub on any laptop or tiny CPU server (`python -m sabha --coordinator --tunnel cloudflared`) and attach/rotate Kaggle GPU workers freely.
4. **Fast-boot cache (optional):** run `bash scripts/build_cache.sh` once on Kaggle, upload the archive as a Kaggle Dataset named `sabha-cache`, and attach it to team notebooks to cut vLLM setup from ~5 min down to ~15 s.

## Continuous research: how the agents keep going for hours

A long run is cut into **waves** (20 to 60 minutes each, chosen from the run length, or set by you). Inside a wave
the agents work as before: scout searches, readers take one paper each (a fresh context per paper), the deep model
folds new cards into each track's claims ledger. When the wave ends, the deep model:

1. writes the wave's **chapter** (`waves/wNN.md`): what it found, what changed in what the team believes, dead ends;
2. **compacts** the state of knowledge (`knowledge.md`, under 900 words): the answer so far, what is established,
   contested, open, the dead ends, the next directions. This is the only history the next wave carries;
3. tends **long-term memory** (below): a few lessons, preferences, facts and sources worth keeping after the run;
4. **re-plans**: keeps, refocuses or retires each track and may open new ones for the open questions.

Then every agent starts the next wave from files only, so a 12-hour run keeps every prompt the same size. The
**living report** (`REPORT.md`, the Report button) is rebuilt from those parts and grows after every paper: where
we stand, the newest notes from the **lab notebook** (every paper as it is read, and a note from the model after each
batch), one chapter per wave, every paper so far. When the run ends the notebook is **refined into the finished
report**: the answer with its confidence, the key findings with their numbers, a comparison table, experiments worth
running, what is still open, and a dossier of every paper with its method, results and quotes. It opens in a full
reader with contents, citation chips that open the paper, a notebook tab and a paper shelf, and downloads as
markdown or prints to PDF. The run length is set on a dial: any length from 15 minutes to 12 hours. A wave also ends early when every track has
run dry, so the agents never sit idle waiting for the clock.

Context engineering in the prompts: the parts that do not change within a wave (the memory lesson, the mission, the
track, your taste, the state of knowledge, the long-term memories picked for this run) come first, so vLLM's prefix
cache keeps hitting; the parts that change (the paper, the nearest claims, the board) come last. Every block has
its own size budget, so the important ones are never cut.

**Long-term memory** (`<data>/memory/`, one file per memory and a `MEMORY.md` index) is what the agents keep across
runs: `owner` (what you like and distrust), `lesson` (searches and habits that worked or failed), `fact` (findings
with their arXiv ids) and `source` (papers, repos, benchmarks worth coming back to). Each run starts from the
memories closest to its question; the gardener adds, updates or deletes a few at every wave. Research, Memory lists
them; delete anything wrong. Talk searches them too.

## Alerts: the box texts you

Crew, **Alerts** sets any of these (all optional, all free except a real phone call):

| Channel | Setup | What you can do |
|---|---|---|
| Phone push (ntfy) | install the ntfy app, subscribe to a long topic name, type the same name in Sabha | read |
| Telegram | @BotFather, /newbot, paste the token, message your bot once, press Find my chat | read and reply: `/status`, `/report`, `/research <question> for 4h`, `/tell <instruction>`, `/finish`, `/stop` |
| WhatsApp | CallMeBot (free; message the number on callmebot.com once for a key, their bot is sometimes full), or Twilio's WhatsApp sandbox (free trial; send it `join <code>`, say hi when you start a box) | read |
| Email | SMTP (for Gmail an app password) | read |
| Phone call | Twilio (paid), or a free Telegram voice call through CallMeBot | rings when a run finishes or breaks |

You hear about: the box being up (with the new link, so you never copy it from the notebook), the models ready, a
run started, every wave (its headline), the run finished (the first sentence of the answer), problems, and 30
minutes before the session ends. Calls ring only for "finished" and "problem". The same settings come from Kaggle /
Colab secrets on every new box: `NTFY_TOPIC`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `WHATSAPP_PHONE`,
`CALLMEBOT_KEY`, `WHATSAPP_PROVIDER`, `TWILIO_WHATSAPP_FROM`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `NOTIFY_EMAIL`, `TWILIO_SID`, `TWILIO_TOKEN`,
`TWILIO_FROM`, `CALL_TO`, `CALL_TELEGRAM_USER`.

## Bigger GPUs, more models

Crew, **Models** shows the box's GPUs, which model serves which role, ready layouts for this hardware and a catalog
with a fit verdict per model (fits, tight, too big, GPU too old), worked out from the weights, the KV cache and
the GPU's memory and compute capability. Search finds any model on Hugging Face (size from its safetensors
metadata, context cost from its config.json). **Use** switches the box live: the supervisor stops the old server,
downloads the new weights and starts vLLM, and the boot strip shows the progress. Agents reach models by role, so
the crew and research keep working.

| Box | Default | Also ready |
|---|---|---|
| Kaggle 2x T4 | Dual Qwen3.5 9B (4-bit) — one per GPU | Qwen3.5 27B (4-bit) TP=2, 4× Small Swarm (2B), Dual 14B, Balanced 9B+4B |
| Colab T4 | Qwen3.5 9B (4-bit) | Qwen3.5 4B |
| Colab L4 | Qwen3.5 9B (4-bit) | full 9B, Qwen3.5 35B-A3B MoE (4-bit) |
| Colab A100 40 GB | Qwen3.5 27B (4-bit) | + a 9B reader, 35B-A3B MoE, gpt-oss 20B |
| Colab A100 80 GB / H100 | Qwen3.5 27B (full precision) | + a 9B reader, 35B-A3B MoE, gpt-oss 120B, Llama 3.3 70B (4-bit) |

On a GPU newer than a T4 the servers run in bf16 with vLLM's own attention kernels; on a T4 in fp16 with Triton
attention. vLLM is pinned to 0.33.0: 0.34.0 fails on the T4 (its FlashInfer JIT kernel does not link on sm75).

## The modes

- **Research.** A literature mission on one screen, instant or continuous: the waves, the living report, one tile
  per research agent (tap for what it is doing and a summary, instruct it from your phone), long-term memory.
  On a phone the form at the top is the whole "give the agents a task" screen; add the page to your home screen.
- **Watch.** A live orbit of your agents, a full transcript of every thought, tool call
  and result, and a timeline of the whole 12-hour session you can scrub back through.
  A `raw` switch shows the exact event JSON. Nothing is hidden.
- **Talk.** Talk with any agent like a colleague. It understands what you want, says a short plan, and looks
  things up in the box's memory (research, councils, missions, chats) or on the web before it answers. Flip the composer to *Mission* and the same message
  becomes a task. The agent plans, works, and the report lands back in the chat.
- **Work.** A mission board. Approve or edit a plan before it runs, whisper a note to
  a running agent, stop, resume, and read the files it produced.
- **Council.** Give it an arXiv id. The hub cuts the paper at its section headings and
  gives each agent one part. They write briefs at the same time, discuss for a few rounds,
  look things up on the web when a point needs it, and the chair writes a verdict. You can
  speak at any time. A message after the verdict starts one more round.
- **Nirmana.** The workshop. **Models**: each GPU is drawn as a vessel holding the models on it. Each model is a
  card with its live state (the vLLM log line while it loads), a context-window slider capped at what fits on its
  GPU, how full its KV cache is right now, tokens per second, a *Try* box that streams a prompt straight at it, and
  *Remove*. *Load a model* takes a curated pick, a Hugging Face search, or a pasted `owner/name` or huggingface.co
  link, checks that it fits, and the box downloads and starts it next to the others. **Flows**: chain stages:
  *Decide* (a model picks a branch and says why), *Think* (your own instructions), *Agent* (a crew agent takes it as
  a real mission with tools), *Search* and *Read* (key-free web). Run one and the work plays out on a lit thread:
  each stage streams its output, a gate lights the option it chose and its reason, and every stage shows its model,
  time to first token, tokens and seconds.

## Research on your phone

The research daemon (`python -m sabha.research.run`, see `docs/RESEARCH_PLAN.md`) reads papers for hours on its
own. The **Research** view is its remote control, built for a phone first. It is the first screen whenever the hub
has a research mission.

- One tile per agent (a track of the mission): what it is doing right now, with a pulse while it works, its card
  count and the paper in hand.
- Tap a tile for a sheet: now doing with the step it is on, a summary on request (one call to the small reader
  model), its recent paper cards (tap one to read it), its report and digest, what it did lately.
- Give instructions from the sheet. An **instruction** stays in force and joins everything that agent reads,
  searches and writes. A **priority topic** steers its next searches. **Clear context** drops its instructions and
  topics, rebuilds its digest from the claims ledger and resets its search counters, while cards and the ledger are
  kept. **Pause** and **Resume** stop and restart one agent.
- **New mission** sends a brief from the phone, to queue behind the current mission or to start now.

Commands travel through one file, `missions/<id>/state/inbox.jsonl`. The daemon applies each within about 15
seconds and writes the result back, so the hub can restart at any time without touching the run.

On the box, next to a running daemon:

```
bash scripts/research_hub.sh
```

It starts the hub detached with a fixed token (log in `/kaggle/working/logs/hub.log`), registers the `deep` and
`reader` servers as models, and writes the phone link to `sabha-research/box_logs/hub_link.txt`. That repo is
private and the daemon pushes it every 10 minutes, so the link reaches you through git. By hand:

```
python -m sabha --tunnel cloudflared --research-repo /kaggle/working/sabha-research \
       --model reader=http://127.0.0.1:8002/v1 --model deep=http://127.0.0.1:8001/v1 --no-think
```

## Try it on your laptop (no GPU, 20 seconds)

```
pip install aiohttp
python -m sabha --demo --no-auth
```

Open http://127.0.0.1:8787. Demo mode uses a scripted mock harness and mock models, so
you can see the whole app move without any model behind it.

## Run it by hand

The notebook cell runs `python sabha/box.py up` (see the top of `sabha/box.py` for its options): it starts the hub
with a tunnel, then a detached supervisor installs the tools (`scripts/box_setup.sh`), starts one vLLM server per
GPU (`sabha/research/serve.sh`), and registers the models and a default crew. `python sabha/box.py status` prints
the state and the link, `python sabha/box.py stop` stops it all. The hub alone is one command:

```
python -m sabha --tunnel cloudflared --data /kaggle/working/sabha_data
```

The token in the link is the only thing protecting a box that can run shell commands.
Do not share the link.

## What is in the box

| Path | What |
|---|---|
| `sabha/` | The hub. One aiohttp process: REST, WebSocket, model launcher, harness runs. |
| `sabha/harness/` | Adapters. `dsh` (real agents), `mock` (demo), `chat` (no tools). |
| `sabha/council.py` | Council sessions: split a paper, briefs, rounds, verdict. |
| `sabha/nirmana.py` | Nirmana: load / remove / resize models from the app, live vLLM numbers, Try, flows and their runs. |
| `sabha/research/` | The research daemon: paper workers, scouting, memory files, `live.py` (what each agent is doing), `inbox.py` (commands from the phone). |
| `sabha/research_api.py` | The hub's Research endpoints: reads the daemon's data repo, queues commands. |
| `scripts/research_hub.sh` | Starts the hub on the box next to a running daemon and writes the phone link. |
| `sabha/webtools.py` | Key-free web access: `websearch`, `papers` (arXiv), `webread`. Standard library only. |
| `web/` | The UI. Plain ES modules and CSS, no build step. |
| `docs/PROTOCOL.md` | The contract between hub and UI. Read this to add a model kind or a harness. |
| `colab/sabha_colab.ipynb` | Launch notebook. |
| `tests/smoke.py` | End-to-end check against the mock and a fake dsh. `python tests/smoke.py` |

Sabha does not contain an agent loop. The thinking and tool use is done by
[DeepSeek Harness](https://www.npmjs.com/package/@deepseek-ai/dsh) in headless JSON mode.
Sabha starts runs, records every event, and shows them to you.

## Models

Anything that speaks the OpenAI chat API works: vLLM, llama.cpp server, TGI, a remote
endpoint. Give each model a `kind` (chat, decision, embedding, custom) so you can tell
them apart in the UI. For agent work the server must support tool calling. On vLLM that
means `--enable-auto-tool-choice --tool-call-parser <parser for your model>`. The parser must
match the model: Qwen3 and Qwen3.5 need `qwen3_xml` (with `hermes` their tool calls are dropped
without an error and the agent only talks). The launch form picks this for you.

Tested on Kaggle's 2x Tesla T4: Qwen3.5-4B on one card and Qwen3.5-9B (4-bit AWQ) on the other,
vLLM 0.33, dsh 0.2.1-rc.5. `scripts/box_setup.sh` installs Node 24, dsh and vLLM on the box.
On a 15 GB card keep `--max-num-seqs 8`. The first start of a model takes about 10 minutes.

Web access. dsh's own `web_search` tool needs a paid search key, so Sabha does not use it.
Every agent run gets three commands on its PATH that need no key: `websearch "query"`,
`papers "query"` (arXiv) and `webread URL` (a page or a PDF as text, 6000 characters at a time,
with `--find WORD` to jump to a term). Search tries DuckDuckGo, then Bing, then Wikipedia.
You can run them yourself: `python -m sabha.webtools search "joint embedding predictive architecture"`.

Free search is weak from cloud machines: measured from a Kaggle box, DuckDuckGo starts sending a captcha
after a few searches, Brave and Mojeek refuse, and Bing often answers with unrelated pages. arXiv search
and page reading stay solid. For reliable web search give the hub one key in its environment:
`TAVILY_API_KEY`, `BRAVE_API_KEY` or `SERPER_API_KEY`. That service is then asked first and the free
engines are the fallback. The launch notebook reads the key from a Colab or Kaggle secret of the same name.

## Status

Early. Work mode is a base that will grow. Custom non-chat models (JEPA-style world
models, decision models with their own API) are planned as plug-ins.
