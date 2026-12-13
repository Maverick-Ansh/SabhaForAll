// Shared with the second code cell in all three launch notebooks.
const notebookStatus = String.raw`# CELL 2 — Phone-Friendly Live Status, Link & Keepalive Heartbeat (safe to re-run anytime)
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
    if os.environ.get("SABHA_MODE") == "worker":
        print("Check this worker in Nirmana on your main hub.", flush=True)
    else:
        print("Open Sabha:", link or "(starting — run Cell 1 first)", flush=True)

show_status()

# Keep session alive (prints a status line every 4 min; set SABHA_STATUS_ONCE=1 to check once and exit)
if os.environ.get("SABHA_STATUS_ONCE") != "1":
    until = box.session_start() + box.SESSION_S
    print(f"\nKeepalive running every {box.BEAT_S // 60} min (stopping this cell does NOT stop Sabha or the models).", flush=True)
    try:
        while time.time() < until:
            time.sleep(box.BEAT_S)
            show_status()
    except KeyboardInterrupt:
        print("Keepalive paused. Sabha keeps running in the background.")`;
