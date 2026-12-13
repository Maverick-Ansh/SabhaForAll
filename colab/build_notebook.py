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
# Sabha on Colab (2-Cell Launcher)

Runtime → Change runtime type → any runtime (**T4**, **L4**, **A100**, **H100**, **TPU** or **CPU**), then run **Cell 1** (prints your link in ~1 min) and **Cell 2** (live status + keepalive).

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


for kind, path in (("kaggle", ROOT / "kaggle" / "sabha_kaggle.ipynb"), ("colab", ROOT / "colab" / "sabha_colab.ipynb")):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(notebook(kind), indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print("wrote", path.relative_to(ROOT))
