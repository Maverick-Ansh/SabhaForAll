"""Writes the 2-cell launcher notebooks: kaggle/sabha_kaggle.ipynb and colab/sabha_colab.ipynb.

Run: python colab/build_notebook.py   (edit this file, never the .ipynb files)
Cell 1: Clones/updates Sabha, boots the Hub + Tunnel + Supervisor + the models that fit the runtime (Dual 9B on
        Kaggle 2x T4, 9B on one T4, 27B on an A100, Ollama on P100 / TPU / CPU), detached, and prints the plan and
        your phone-ready Sabha link in ~1 minute.
Cell 2: Phone-friendly Status, Link & Keepalive Heartbeat — safe to re-run anytime without restarting models.
"""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = "https://github.com/Maverick-Ansh/SabhaForAll.git"

INTRO = {
    "kaggle": """
# Sabha on Kaggle (2-Cell Phone-Ready Launcher)

Your own **Dual-9B AI Council, Code Codex, Research & Paper Study Studio** running on **Kaggle 2x Tesla T4** with **Dual Qwen3.5-9B (4-bit, one per GPU)** by default:
- **Watch (default tab):** live lotus orbit of your agents, full transcript, and session timeline.
- **Code Codex:** open any GitHub repo, `.ipynb`, PDF, or source file for line-by-line explanations, code-proven architecture maps, and Ask the Map.
- **Council (Study):** read any arXiv paper with 4 interactive guides (*Atlas*, *Vernier*, *Lantern*, *Horizon*), KaTeX math, and exact highlights.
- **Talk, Research, Desk, Nirmana & Ira:** multi-agent Talk with instant voice, continuous multi-wave research, verified file analysis, visual `MakeYourWorkFlow` plays & `Fan Favourites`, plus **Ira** — your personal executive agent with 5 animated Pixar-3D companions, free neural voice lip-sync, voice brain-dump scheduling, and Anthropic-style self-refining memory.

### How to run (even from your phone):
1. Right panel → **Session options**: Accelerator **GPU T4 x2** (best; **P100**, TPU and CPU work too, see the table below), Internet **ON**.
2. **Run Cell 1** — boots Sabha & starts loading **2x Qwen3.5-9B (4-bit)** (one per T4) in the background, and prints your private Sabha link in ~1 minute.
3. **Run Cell 2** — shows live GPU & model readiness, re-prints your link, and keeps the Kaggle session alive with a gentle 4-minute heartbeat.
### Models spin up to fit your hardware (automatic)
Cell 1 detects the runtime and prints what it found, the engine, what each agent runs, and the other layouts that fit.

| Your runtime | Engine | Default | Other layouts that fit |
|---|---|---|---|
| Colab free: 1x T4 | vLLM | Qwen3.5 9B (4-bit), 32k context | Architect 14B, Coder 14B (8k), Fast 4B, 2B pair |
| Colab: L4 | vLLM | Qwen3.5 9B (4-bit), 32k | gpt-oss 20B, 9B + 2B reader, Architect / Coder 14B (32k) |
| Colab: A100 40 GB | vLLM | Qwen3.5 27B (4-bit) | 27B + 9B reader, 35B-A3B MoE, gpt-oss 20B |
| Colab: A100 80 GB, H100, RTX PRO 6000 | vLLM | Qwen3.5 27B (full precision) | 27B + 9B reader, 35B-A3B MoE, gpt-oss 120B, Llama 3.3 70B |
| Kaggle: 2x T4 | vLLM | Dual 9B (one per GPU) | 27B over both GPUs, Dual 14B, 9B + 4B, 4x 2B swarm |
| Kaggle: P100 | Ollama on the GPU | Qwen3.5 9B (4-bit GGUF), 32k | Architect 14B, Coder 14B, Fast 4B |
| Colab or Kaggle: CPU only | Ollama on the CPU | Qwen3.5 2B (12 GB RAM) or 4B (30 GB+) | 0.8B, 9B (slow) |
| Colab or Kaggle: TPU | Ollama on the TPU VM's CPU | 4B (small VMs) or 35B-A3B MoE (big VMs) | 9B, 2B, 0.8B |

To pick another layout, set `SABHA_PRESET` to its id (Cell 1 prints them) before running Cell 1, or switch live in the app's **Models** panel.
""",
    "colab": """
# Sabha on Google Colab (Single or Multi-Colab 2×–4× T4 Pool)

Kaggle GPU queue backed up? Run Sabha on **1 Colab runtime** (**T4**, **L4**, **A100**, **H100**, **TPU**, or **CPU**), or pool **2, 3, or 4+ Colab T4/L4/A100 accounts** into ONE unified Sabha with automatic load balancing, failover, and fleet-aware Nirmana presets!

### Option A — Primary Hub (Colab Account #1):
1. Runtime → Change runtime type → any runtime (**T4**, **L4**, **A100**, **H100**, **TPU** or **CPU**).
2. **Run Cell 1** — detects your hardware, boots Sabha + the best-fit model(s), and prints your private Sabha link in ~1 min.
3. **Run Cell 2** — shows live GPU & fleet status and keeps your Colab session alive.

### Option B — Pool Extra Colab Accounts (#2, #3, #4+) in 10 Seconds:
Open **Nirmana → + Add Colab T4 Account** (or ask **Ira**: *"give me a Colab worker cell"*), copy the 3-line snippet, and paste it into a new Colab notebook on Account #2 / #3 / #4 — or simply paste the `SABHA_JOIN` link into `colab/sabha_colab_worker.ipynb`!

### Models spin up to fit your hardware (automatic)
Cell 1 detects the runtime and prints what it found, the engine, what each agent runs, and the other layouts that fit.

| Your runtime | Engine | Default | Other layouts that fit |
|---|---|---|---|
| Colab free: 1x T4 | vLLM | Qwen3.5 9B (4-bit), 32k context | Architect 14B, Coder 14B (8k), Fast 4B, 2B pair |
| Colab: L4 | vLLM | Qwen3.5 9B (4-bit), 32k | gpt-oss 20B, 9B + 2B reader, Architect / Coder 14B (32k) |
| Colab: A100 40 GB | vLLM | Qwen3.5 27B (4-bit) | 27B + 9B reader, 35B-A3B MoE, gpt-oss 20B |
| Colab: A100 80 GB, H100, RTX PRO 6000 | vLLM | Qwen3.5 27B (full precision) | 27B + 9B reader, 35B-A3B MoE, gpt-oss 120B, Llama 3.3 70B |
| Kaggle: 2x T4 | vLLM | Dual 9B (one per GPU) | 27B over both GPUs, Dual 14B, 9B + 4B, 4x 2B swarm |
| Kaggle: P100 | Ollama on the GPU | Qwen3.5 9B (4-bit GGUF), 32k | Architect 14B, Coder 14B, Fast 4B |
| Colab or Kaggle: CPU only | Ollama on the CPU | Qwen3.5 2B (12 GB RAM) or 4B (30 GB+) | 0.8B, 9B (slow) |
| Colab or Kaggle: TPU | Ollama on the TPU VM's CPU | 4B (small VMs) or 35B-A3B MoE (big VMs) | 9B, 2B, 0.8B |

To pick another layout, set `SABHA_PRESET` to its id (Cell 1 prints them) before running Cell 1, or switch live in the app's **Models** panel.
""",
}

CELL_1 = f"""
# CELL 1 — Boot Sabha + Load the Models That Fit This Runtime + Wake 2 Agents
import importlib, os, subprocess, sys

# Models are picked for the hardware Sabha finds (it prints the plan): vLLM on T4 / L4 / A100 / H100,
# Ollama on Kaggle's P100 and on TPU or CPU runtimes. Kaggle 2x T4 default: Dual 9B, one Qwen3.5-9B per GPU.
# To choose another layout, set its id (the cell prints the ones that fit), for example:
# os.environ["SABHA_PRESET"] = "strong-27b"      # Kaggle 2x T4: Qwen3.5 27B across both GPUs
# os.environ["SABHA_PRESET"] = "architect-14b"   # one T4 or L4: Qwen3 14B
# os.environ["SABHA_PRESET"] = "fast-4b"         # one T4: Qwen3.5 4B, about twice as fast
os.environ["SABHA_KEEPALIVE"] = "0"  # return as soon as the link is printed (Cell 2 handles status & keepalive)

# Optional: paste a Sabha Hub join link to run this notebook as a Multi-Colab GPU Worker (Account #2, #3, #4+)
# os.environ["SABHA_JOIN"] = "https://....trycloudflare.com/#join=sjw_..."
# os.environ["SABHA_ROLE"] = "reader"         # optional: deep | reader | m3 | m4
# os.environ["SABHA_LABEL"] = "Colab-T4-2"    # optional: friendly node label in Nirmana

# --- Optional settings (or add them as Kaggle / Colab Secrets once): ---
# os.environ["TAVILY_API_KEY"] = "tvly-..."   # optional: better web search
# os.environ["SABHA_NEW_LINK"] = "1"          # optional: fresh tunnel link (models stay loaded)
# os.environ["NTFY_TOPIC"] = "sabha-..."      # optional: phone push alerts via ntfy app

BRANCH = os.environ.get("SABHA_BRANCH") or "main"
BASE = ("/kaggle/working" if any(k.startswith("KAGGLE_") for k in os.environ) else "/content" if any(k.startswith("COLAB_") for k in os.environ)
        else next((d for d in ("/kaggle/working", "/content") if os.path.isdir(d)), os.path.expanduser("~")))
APP = os.path.join(BASE, "sabha")
if os.path.isdir(os.path.join(APP, ".git")):
    subprocess.run(["git", "-C", APP, "fetch", "-q", "--depth", "1", "origin", BRANCH], check=False)
    subprocess.run(["git", "-C", APP, "checkout", "-q", "-B", BRANCH, "FETCH_HEAD"], check=False)
else:
    r = subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", BRANCH, "{REPO}", APP], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("Could not download Sabha: turn Internet ON in Session options, then run Cell 1 again. " + r.stderr[-200:])
if APP not in sys.path:
    sys.path.insert(0, APP)
import sabha.box as box
box = importlib.reload(box)
link = box.up()
if link:
    print("\\nNext step: tap the link above on your phone/laptop, and run Cell 2 to watch model readiness & keep the session alive.")
"""

CELL_2 = """
# CELL 2 — Phone-Friendly Live Status, Link & Keepalive Heartbeat (safe to re-run anytime)
import os, subprocess, sys, time

BASE = ("/kaggle/working" if any(k.startswith("KAGGLE_") for k in os.environ) else "/content" if any(k.startswith("COLAB_") for k in os.environ)
        else next((d for d in ("/kaggle/working", "/content") if os.path.isdir(d)), os.path.expanduser("~")))
APP = os.path.join(BASE, "sabha")
if APP not in sys.path:
    sys.path.insert(0, APP)
import sabha.box as box

def show_status():
    print(f"=== Sabha [{time.strftime('%H:%M:%S UTC', time.gmtime())}] ===", flush=True)
    print(subprocess.getoutput("nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total --format=csv,noheader"), flush=True)
    print("Status:", box.status_line(), flush=True)
    link = box.hub_link()
    print("Open Sabha:", link or "(starting — run Cell 1 first)", flush=True)

show_status()

# Keep session alive (prints a status line every 4 min; set SABHA_KEEPALIVE=0 to check once and exit)
if os.environ.get("SABHA_KEEPALIVE", "1") != "0":
    until = box.session_start() + box.SESSION_S
    print(f"\\nKeepalive running every {box.BEAT_S // 60} min (stopping this cell does NOT stop Sabha or the models).", flush=True)
    try:
        while time.time() < until:
            time.sleep(box.BEAT_S)
            show_status()
    except KeyboardInterrupt:
        print("Keepalive paused. Sabha and your 2 agents keep running in the background.")
"""

KAGGLE_META = {"accelerator": "nvidiaTeslaT4", "isGpuEnabled": True, "isInternetEnabled": True,
               "language": "python", "sourceType": "notebook", "dataSources": []}


def lines(text):
    t = text.strip("\n").split("\n")
    return [x + "\n" for x in t[:-1]] + [t[-1]]


def notebook(kind):
    meta = {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"}}
    if kind == "kaggle":
        meta["kaggle"] = KAGGLE_META
    else:
        meta["accelerator"] = "GPU"
        meta["colab"] = {"gpuType": "T4", "provenance": []}
    return {
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": lines(INTRO[kind])},
            {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": lines(CELL_1)},
            {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": lines(CELL_2)},
        ],
        "metadata": meta,
        "nbformat": 4,
        "nbformat_minor": 5,
    }


WORKER_INTRO = """
# Sabha Multi-Colab Worker (Pool Account #2, #3, #4+ into ONE Sabha)

Use this 1-cell worker notebook on your 2nd, 3rd, or 4th Google Colab account to pool extra **T4 / L4 / A100** GPUs into your main Sabha Hub!

### Steps (10 seconds):
1. Runtime → Change runtime type → **T4 GPU** (or L4 / A100).
2. In your main Sabha app, open **Nirmana → + Add Colab T4** (or ask **Ira**) and copy your scoped `SABHA_JOIN` URL (`https://....trycloudflare.com/#join=sjw_...`).
3. Paste it into `SABHA_JOIN` below and press **Run** — this GPU automatically joins your Sabha fleet with zero admin-token exposure and zero Colab secret popups!
"""

WORKER_CELL_1 = f"""
# WORKER CELL — Join an Existing Sabha Hub (Scoped Token, Silent Colab Boot)
import os, urllib.request

# 1. Paste your Hub's scoped join link from Nirmana -> "+ Add Colab T4" (or from Ira):
SABHA_JOIN = ""  # e.g. "https://xxxx.trycloudflare.com/#join=sjw_..."

# 2. Optional overrides (leave blank for automatic role & label):
SABHA_LABEL = "Colab-T4-2"   # e.g. "Colab-T4-2", "Colab-T4-3", "Colab-T4-4"
SABHA_ROLE = "reader"        # "reader" (2nd account), "deep" (3rd account), or "m3"/"m4"
SABHA_MODEL = ""             # optional HF model override, e.g. "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ"
BRANCH = os.environ.get("SABHA_BRANCH") or "main"

if not SABHA_JOIN.strip():
    raise SystemExit("Paste your Hub's SABHA_JOIN link above (from Nirmana -> + Add Colab T4), then re-run this cell.")

os.environ.update(
    SABHA_MODE="worker",
    SABHA_BRANCH=BRANCH,
    SABHA_JOIN=SABHA_JOIN.strip(),
    SABHA_LABEL=SABHA_LABEL.strip(),
    SABHA_ROLE=SABHA_ROLE.strip(),
    SABHA_COLAB_SECRETS="0",
    SABHA_KEEPALIVE="0",
)
if SABHA_MODEL.strip():
    os.environ["SABHA_MODEL"] = SABHA_MODEL.strip()

exec(urllib.request.urlopen(f"https://raw.githubusercontent.com/Maverick-Ansh/SabhaForAll/{{BRANCH}}/scripts/join.py").read())
"""


def worker_notebook():
    meta = {
        "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
        "language_info": {"name": "python"},
        "accelerator": "GPU",
        "colab": {"gpuType": "T4", "provenance": []},
    }
    return {
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": lines(WORKER_INTRO)},
            {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": lines(WORKER_CELL_1)},
            {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": lines(CELL_2)},
        ],
        "metadata": meta,
        "nbformat": 4,
        "nbformat_minor": 5,
    }


for kind, path in (("kaggle", ROOT / "kaggle" / "sabha_kaggle.ipynb"), ("colab", ROOT / "colab" / "sabha_colab.ipynb")):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(notebook(kind), indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print("wrote", path.relative_to(ROOT))

worker_path = ROOT / "colab" / "sabha_colab_worker.ipynb"
worker_path.write_text(json.dumps(worker_notebook(), indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
print("wrote", worker_path.relative_to(ROOT))
