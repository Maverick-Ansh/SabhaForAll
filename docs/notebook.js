// Shared with the second code cell in all three launch notebooks.
const notebookStatus = String.raw`# CELL 2 — Phone-Friendly Live Status, Link & Anti-Idle Keepalive (CPU & GPU safe, re-run anytime)
import importlib, os, sys

BASE = ("/kaggle/working" if any(k.startswith("KAGGLE_") for k in os.environ) else "/content" if any(k.startswith("COLAB_") for k in os.environ)
        else next((d for d in ("/kaggle/working", "/content") if os.path.isdir(d)), os.path.expanduser("~")))
APP = os.path.join(BASE, "sabha")
if APP not in sys.path:
    sys.path.insert(0, APP)
import sabha.box as box
box = importlib.reload(box)

# Works on both CPU (Ollama) and GPU (vLLM): installs the non-blocking 55s Colab Web Worker + WakeLock
# anti-idle heartbeat, shows live CPU/RAM or GPU + Codex/Research status in place, and auto-revives the
# hub/tunnel if dropped. Set SABHA_STATUS_ONCE=1 (or SABHA_KEEPALIVE=0) to check once and exit.
once = os.environ.get("SABHA_STATUS_ONCE") == "1" or os.environ.get("SABHA_KEEPALIVE", "1") == "0"
box.keepalive(once=once)`;
