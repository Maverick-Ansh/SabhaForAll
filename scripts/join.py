"""Minimal one-cell bootstrap for Sabha on Kaggle, Colab, or any Linux GPU/CPU box.

Solo hub (1 cell):
    import os, urllib.request
    exec(urllib.request.urlopen("https://raw.githubusercontent.com/Maverick-Ansh/SabhaForAll/main/scripts/join.py").read())

Multi-Colab / Team GPU worker (3 lines, scoped join token — never shares the hub's master token):
    import os, urllib.request
    os.environ.update(SABHA_MODE="worker", SABHA_JOIN="https://....trycloudflare.com/#join=sjw_...")
    exec(urllib.request.urlopen("https://raw.githubusercontent.com/Maverick-Ansh/SabhaForAll/main/scripts/join.py").read())

Optional worker env overrides:
    SABHA_LABEL="Colab-T4-2"                 # friendly node name in Nirmana
    SABHA_ROLE="reader"                      # pin single-GPU worker role (deep|reader|m3..m8)
    SABHA_MODEL="Qwen/Qwen2.5-Coder-14B-Instruct-AWQ"  # override HF model on this worker

Headless coordinator (no local GPU needed — run on a laptop or tiny VPS, pool Colab/Kaggle boxes):
    os.environ["SABHA_MODE"] = "coordinator"
"""
import importlib
import os
import subprocess
import sys

REPO = os.environ.get("SABHA_REPO") or "https://github.com/Maverick-Ansh/SabhaForAll.git"
BRANCH = os.environ.get("SABHA_BRANCH") or "main"
BASE = os.environ.get("SABHA_BASE") or next(
    (d for d in ("/kaggle/working", "/content") if os.path.isdir(d)),
    os.path.expanduser("~"),
)
APP = os.path.join(BASE, "sabha")

# On Colab worker nodes, never block the cell with 20+ "Secrets Access" popups.
if os.environ.get("SABHA_JOIN") or (os.environ.get("SABHA_MODE") or "").strip().lower() == "worker":
    os.environ.setdefault("SABHA_MODE", "worker")
    os.environ.setdefault("SABHA_COLAB_SECRETS", "0")
    os.environ.setdefault("SABHA_KEEPALIVE", "0")

if os.path.isdir(os.path.join(APP, ".git")):
    subprocess.run(["git", "-C", APP, "fetch", "-q", "origin", BRANCH], check=False)
    subprocess.run(["git", "-C", APP, "checkout", "-q", BRANCH], check=False)
    subprocess.run(["git", "-C", APP, "pull", "-q", "--ff-only"], check=False)
else:
    cmd = ["git", "clone", "-q", "--depth", "1", "-b", BRANCH, REPO, APP]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(
            "Could not download Sabha: is Internet ON? "
            "(Kaggle: Right panel > Session options > Internet ON.) "
            + r.stderr[-240:]
        )

if APP not in sys.path:
    sys.path.insert(0, APP)

import sabha.box as box  # noqa: E402
box = importlib.reload(box)
box.up()
