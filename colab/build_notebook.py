"""Writes the 2-cell launcher notebooks: kaggle/sabha_kaggle.ipynb and colab/sabha_colab.ipynb.

Run: python colab/build_notebook.py   (edit this file, never the .ipynb files)
Cell 1: Clones/updates Sabha, boots the Hub + Tunnel + Supervisor + Dual 9B models (2x Qwen3.5 9B 4-bit, one per GPU)
        detached, and prints your phone-ready Sabha link in ~1 minute.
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
1. Right panel → **Session options**: Accelerator **GPU T4 x2**, Internet **ON**.
2. **Run Cell 1** — boots Sabha & starts loading **2x Qwen3.5-9B (4-bit)** (one per T4) in the background, and prints your private Sabha link in ~1 minute.
3. **Run Cell 2** — shows live GPU & model readiness, re-prints your link, and keeps the Kaggle session alive with a gentle 4-minute heartbeat.
""",
    "colab": """
# Sabha on Colab (2-Cell Launcher)

Runtime → Change runtime type → **T4 / L4 / A100 GPU**, then run **Cell 1** (prints your link in ~1 min) and **Cell 2** (live status + keepalive).
""",
}

CELL_1 = f"""
# CELL 1 — Boot Sabha + Load Dual 9B Models (2x Qwen3.5-9B 4-bit, one per T4) + Wake 2 Agents
import importlib, os, subprocess, sys

# Model preset on Kaggle 2x T4:
#   "dual9b"   -> Qwen3.5-9B-AWQ-4bit (GPU 0) + Qwen3.5-9B-AWQ-4bit (GPU 1) (2x parallel 9B, single download) [DEFAULT]
#   "27b"      -> Qwen3.5-27B-AWQ-4bit across both T4s (TP=2, strongest reasoning & code architecture)
#   "dual14b"  -> Qwen3-14B-AWQ (GPU 0) + Qwen2.5-Coder-14B-Instruct-AWQ (GPU 1) (two dedicated 14B models)
#   "balanced" -> Qwen3.5-9B-AWQ (GPU 0) + Qwen3.5-4B (GPU 1) (fastest paper throughput)
os.environ.setdefault("SABHA_PRESET", "dual9b")
os.environ["SABHA_KEEPALIVE"] = "0"  # return as soon as the link is printed (Cell 2 handles status & keepalive)

# --- Optional settings (or add them as Kaggle / Colab Secrets once): ---
# os.environ["TAVILY_API_KEY"] = "tvly-..."   # optional: better web search
# os.environ["SABHA_NEW_LINK"] = "1"          # optional: fresh tunnel link (models stay loaded)
# os.environ["NTFY_TOPIC"] = "sabha-..."      # optional: phone push alerts via ntfy app

BRANCH = os.environ.get("SABHA_BRANCH") or "main"
BASE = next((d for d in ("/kaggle/working", "/content") if os.path.isdir(d)), os.path.expanduser("~"))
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

BASE = next((d for d in ("/kaggle/working", "/content") if os.path.isdir(d)), os.path.expanduser("~"))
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
