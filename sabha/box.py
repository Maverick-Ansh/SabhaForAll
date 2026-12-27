"""Bring up a whole Sabha box from one notebook cell (Kaggle or Colab). Standard library only.

    python sabha/box.py up          what the notebook cell runs (through runpy)
    python sabha/box.py supervise   detached helper started by `up`
    python sabha/box.py status      one status line and the link
    python sabha/box.py stop        stop the hub, the supervisor and the model servers

`up` checks the GPUs, starts the hub with its tunnel (detached) and the supervisor (detached),
prints the link, then prints one status line every few minutes so Kaggle does not stop an idle
kernel. Running it again starts nothing twice: every process is looked up in /proc first.

`supervise` installs the tools (scripts/box_setup.sh) while the model weights download, starts one
vLLM server per model outside the hub (sabha/research/serve.sh), registers the models and a default
crew in the hub, and writes <data>/boot.json, which the app shows as the boot strip (GET /api/boot).

Environment (all optional)
    SABHA_KEEPALIVE=0      `up` returns as soon as the link is printed (no heartbeat loop)
    SABHA_NEW_LINK=1       restart only the hub, for a fresh tunnel link (models keep running)
    SABHA_MODELS=0         start no model servers (hub only)
    SABHA_DEEP_MODEL, SABHA_READER_MODEL    Hugging Face ids of the two models (first boot; the app's Models
                           panel writes <data>/run/layout.json, and the supervisor switches models live)
    SABHA_BASE, SABHA_DATA, SABHA_PORT, SABHA_TUNNEL (cloudflared | ngrok | none), SABHA_TOKEN
    TAVILY_API_KEY, HF_TOKEN, SABHA_GIT_REPO, SABHA_GIT_TOKEN    also read from Kaggle / Colab secrets;
                           they fill empty fields of <data>/settings.json (the app can change them later)
"""
from __future__ import annotations

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP not in sys.path:  # `python sabha/box.py` puts sabha/ on the path, not the repo: the catalog lives in the package
    sys.path.insert(0, APP)
from sabha import catalog  # noqa: E402  (standard library only, like this file)


def _base() -> str:
    if os.environ.get("SABHA_BASE"):
        return os.environ["SABHA_BASE"]
    # The platform's own environment first: a stray /kaggle/working on Colab must not move the data.
    if any(k.startswith("KAGGLE_") for k in os.environ) and os.path.isdir("/kaggle/working"):
        return "/kaggle/working"
    if any(k.startswith("COLAB_") for k in os.environ) and os.path.isdir("/content"):
        return "/content"
    for d in ("/kaggle/working", "/content"):
        if os.path.isdir(d):
            return d
    return os.path.expanduser("~")


BASE = _base()
DATA = os.environ.get("SABHA_DATA") or os.path.join(BASE, "sabha_data")
LOGS = os.path.join(DATA, "logs")
RUN = os.path.join(DATA, "run")
PORT = int(os.environ.get("SABHA_PORT") or 8787)
TUNNEL = os.environ.get("SABHA_TUNNEL") or "cloudflared"


def box_mode() -> str:
    """'hub' (full box), 'worker' (slim GPU-only node joining a hub), or 'coordinator' (no local GPU)."""
    m = (os.environ.get("SABHA_MODE") or "").strip().lower()
    if m in ("hub", "worker", "coordinator"):
        return m
    if os.environ.get("SABHA_JOIN"):
        return "worker"
    return "hub"
BOOT = os.path.join(DATA, "boot.json")
SETTINGS = os.path.join(DATA, "settings.json")
LAYOUT = os.path.join(RUN, "layout.json")  # which model serves which role on which GPUs (sabha/catalog.py; the app writes it)
HUB_MARK = f"-m sabha --host 127.0.0.1 --port {PORT} "
SUP_MARK = "box.py supervise"
SESSION_S = 11.5 * 3600
BEAT_S = int(os.environ.get("SABHA_BEAT_S") or (60 if (any(k.startswith("COLAB_") for k in os.environ) or os.path.isdir("/content/sample_data")) else 240))
SECRET_NAMES = {"TAVILY_API_KEY": "tavily_key", "HF_TOKEN": "hf_token", "BRAVE_API_KEY": "brave_key", "SERPER_API_KEY": "serper_key",
                "SABHA_GIT_REPO": "git_repo", "SABHA_GIT_TOKEN": "git_token"}
NOTIFY = os.path.join(DATA, "notify.json")
PERSONAL = os.path.join(DATA, "personal", "personal.json")
PERSONAL_SECRETS = {  # secret name -> (section, field); the same table as ENV in sabha/personal/__init__.py
    "CALENDAR_ICS_URL": ("calendar", "ics_url"), "IMAP_HOST": ("mail", "imap_host"), "OWNER_NAME": ("owner", "name"),
    "OWNER_EMAIL": ("owner", "email"), "OWNER_PHONE": ("owner", "phone"), "OWNER_TZ": ("owner", "tz")}
NOTIFY_SECRETS = {  # secret name -> (channel, field); the same table as SECRET_ENV in sabha/notify.py
    "NTFY_TOPIC": ("ntfy", "topic"), "TELEGRAM_BOT_TOKEN": ("telegram", "bot_token"), "TELEGRAM_CHAT_ID": ("telegram", "chat_id"),
    "WHATSAPP_PHONE": ("whatsapp", "phone"), "CALLMEBOT_KEY": ("whatsapp", "apikey"),
    "WHATSAPP_PROVIDER": ("whatsapp", "provider"), "TWILIO_WHATSAPP_FROM": ("whatsapp", "twilio_from"),
    "SMTP_HOST": ("email", "host"), "SMTP_PORT": ("email", "port"), "SMTP_USER": ("email", "user"),
    "SMTP_PASSWORD": ("email", "password"), "NOTIFY_EMAIL": ("email", "to"),
    "TWILIO_SID": ("call", "twilio_sid"), "TWILIO_TOKEN": ("call", "twilio_token"), "TWILIO_FROM": ("call", "twilio_from"),
    "CALL_TO": ("call", "to"), "CALL_TELEGRAM_USER": ("call", "telegram_user"),
}
NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}}
ANSI = re.compile(r"\x1b\[[0-9;]*m")
LOG_PREFIX = re.compile(r"^(\(\w+ pid=\d+\)\s*)?((INFO|WARNING|ERROR|DEBUG)\s+[\d\-]+\s+[\d:]+\s*)?(\[[^\]]*\]\s*)?")
CREW = [  # name, role, preferred model role, hue, persona
    ("Lead", "chairs the council and keeps it on the question", "deep", "sky",
     "You weigh what the others say and look for the one thing that decides the question."),
    ("Scout", "reads fast and reports what is there", "reader", "mint",
     "You find things fast and report what is really there, with numbers and sources."),
    ("Critic", "doubts every claim until it sees the evidence", "deep", "rose",
     "You are a sceptical reviewer. You look for missing controls, weak baselines and claims bigger than the evidence."),
    ("Builder", "asks how you would reproduce it", "reader", "sun",
     "You are an engineer who would have to reproduce this work. You care about what is specified well enough to build."),
]


def say(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- small helpers


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path: str, obj, mode: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def tail(path: str, n: int = 2000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(size - n, 0))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def find(marker: str) -> int:
    """Pid of a live process whose command line contains marker (0 = none). Zombies have no command line."""
    me = os.getpid()
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return 0
    for pid in sorted(pids):
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace") + " "
        except OSError:
            continue
        if marker in cmd:
            return pid
    return 0


def spawn(args: list[str], log: str, env: dict | None = None, fresh_log: bool = False) -> int:
    """Start a detached process (its own session) with output in a log file."""
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "wb" if fresh_log else "ab") as f:
        p = subprocess.Popen(args, cwd=APP, env=env or box_env(), stdin=subprocess.DEVNULL, stdout=f,
                             stderr=subprocess.STDOUT, start_new_session=True)
    return p.pid


def kill_group(pid: int, grace: float = 8.0) -> None:
    if not pid:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        t0 = time.time()
        while time.time() - t0 < grace:
            if not os.path.exists(f"/proc/{pid}/cmdline") or not tail(f"/proc/{pid}/cmdline", 10):
                return
            time.sleep(0.3)


def http_json(method: str, url: str, body=None, token: str = "", timeout: float = 8):
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


def port_up(port: int) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=3).read()
        return True
    except Exception:
        return False


def get_token() -> str:
    if os.environ.get("SABHA_TOKEN"):
        return os.environ["SABHA_TOKEN"]
    path = os.path.join(DATA, ".token")
    try:
        tok = open(path, encoding="utf-8").read().strip()
    except OSError:
        tok = ""
    if not tok:
        tok = secrets.token_urlsafe(18)
        os.makedirs(DATA, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(tok)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return tok


def _writable(d: str) -> bool:
    try:
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, f".w{os.getpid()}")
        open(f, "w").close()
        os.remove(f)
        return True
    except OSError:
        return False


def frozen_root_env() -> dict:
    """Kaggle freezes the root overlay read-only once a session writes too much (about 86 GB seen): /tmp and
    ~/.cache refuse every write, /kaggle/working still takes them. Then caches and temp files move there."""
    home_cache = os.path.join(os.path.expanduser("~"), ".cache")
    if _writable(home_cache) and _writable(os.environ.get("TMPDIR") or "/tmp"):
        return {}
    w = os.path.dirname(DATA.rstrip("/")) if DATA else "/kaggle/working"
    env = {"TMPDIR": f"{w}/tmp", "HF_HOME": f"{w}/hf", "XDG_CACHE_HOME": f"{w}/cache", "TRITON_CACHE_DIR": f"{w}/cache/triton",
           "MPLCONFIGDIR": f"{w}/cache/mpl", "VLLM_CACHE_ROOT": f"{w}/cache/vllm", "TORCHINDUCTOR_CACHE_DIR": f"{w}/cache/inductor"}
    for d in env.values():
        os.makedirs(d, exist_ok=True)
    return env


def box_env() -> dict:
    env = dict(os.environ)
    frozen = frozen_root_env()
    if frozen:
        say("the root disk is read-only (Kaggle's scratch quota): caches and temp files go to " + frozen["TMPDIR"].rsplit("/", 1)[0])
        env.update(frozen)
    env["PATH"] = "/usr/local/bin:" + env.get("PATH", "")  # Node 24, dsh and the vllm link live there
    env.update(SABHA_TOKEN=get_token(), PYTHONUNBUFFERED="1", SABHA_LOGS=LOGS, SABHA_RUN=RUN, SABHA_DATA=DATA)
    if not env.get("SABHA_CACHE_DIR") and os.path.isdir("/kaggle/input/sabha-cache"):
        env["SABHA_CACHE_DIR"] = "/kaggle/input/sabha-cache"
    alt_vllm = os.path.join(DATA, "vllm", "bin", "vllm")
    if not env.get("VLLM") and not os.path.isfile("/opt/vllm/bin/vllm") and os.path.isfile(alt_vllm):
        env["VLLM"] = alt_vllm
    hf = (read_json(SETTINGS, {}) or {}).get("hf_token") or ""
    if hf and not env.get("HF_TOKEN"):
        env["HF_TOKEN"] = hf
    return env


def _is_kaggle() -> bool:
    """True only on an actual Kaggle runtime (Google Colab containers also ship an empty /kaggle dir)."""
    if any(k.startswith("KAGGLE_") for k in os.environ) or os.environ.get("KAGGLE_KERNEL_RUN_TYPE"):
        return True
    return os.path.isdir("/kaggle/working") and not _in_colab()


def secret(name: str) -> str:
    """An optional value: environment first, then Kaggle Secrets, then Colab secrets. Never raises."""
    v = (os.environ.get(name) or "").strip()
    if v:
        return v
    if _is_kaggle():
        try:
            from kaggle_secrets import UserSecretsClient  # type: ignore
            return (UserSecretsClient().get_secret(name) or "").strip()
        except Exception:
            return ""
    # On Colab worker nodes secrets are never needed. SABHA_COLAB_SECRETS=0 turns lookup off.
    if os.environ.get("SABHA_COLAB_SECRETS") == "0" or box_mode() == "worker":
        return ""
    try:
        from google.colab import userdata  # type: ignore
        return (userdata.get(name) or "").strip()
    except Exception:
        return ""


def import_secrets() -> list[str]:
    """Copy optional secrets into empty fields of settings.json. Returns the names that were filled."""
    # Each lookup in Colab can check userdata; cache empty optional lookups once per box session so
    # re-running Cell 1 stays fast. Always re-check HF_TOKEN if hf_token is still empty so cloud history
    # auto-hydrates as soon as HF_TOKEN is enabled in Colab/Kaggle secrets.
    checked_p = os.path.join(RUN, "secrets_checked.json")
    checked = set() if os.environ.get("SABHA_RECHECK_SECRETS") == "1" else set(read_json(checked_p, []) or [])
    tried = []

    def secret_once(name: str) -> str:
        if name in checked and name != "HF_TOKEN" and not os.environ.get(name):
            return ""
        v = secret(name)
        if name != "HF_TOKEN" or v:
            tried.append(name)
        return v
    cur = read_json(SETTINGS, {}) or {}
    got = []
    for name, field in SECRET_NAMES.items():
        if cur.get(field):
            continue
        v = secret_once(name)
        if v:
            cur[field] = v
            got.append(name)
    if got:
        write_json(SETTINGS, cur, 0o600)
    note = read_json(NOTIFY, {}) or {}
    n_got = []
    for name, (ch, field) in NOTIFY_SECRETS.items():
        if (note.get(ch) or {}).get(field):
            continue
        v = secret_once(name)
        if v:
            note.setdefault(ch, {})[field] = v
            n_got.append(name)
    if n_got:
        if (note.get("call") or {}).get("telegram_user") and not (note["call"].get("twilio_sid")):
            note["call"].setdefault("provider", "telegram")
        write_json(NOTIFY, note, 0o600)
    pers = read_json(PERSONAL, {}) or {}
    p_got = []
    for name, (sec, field) in PERSONAL_SECRETS.items():
        if (pers.get(sec) or {}).get(field):
            continue
        v = secret_once(name)
        if v:
            pers.setdefault(sec, {})[field] = v
            p_got.append(name)
    if p_got:
        os.makedirs(os.path.dirname(PERSONAL), exist_ok=True)
        write_json(PERSONAL, pers, 0o600)
    n_got += p_got
    if tried:
        try:
            os.makedirs(RUN, exist_ok=True)
            write_json(checked_p, sorted(checked | set(tried)))
        except OSError:
            pass
    return got + n_got


# ---------------------------------------------------------------- GPUs and the model layout


def gpus() -> list[dict]:
    if os.environ.get("SABHA_FORCE_CPU") == "1":  # treat the box as GPU-less everywhere: printout, layout, the app's panel
        return []
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,name,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) >= 3 and p[0].isdigit():
            try:
                rows.append({"index": int(p[0]), "name": p[1], "mem_mb": int(float(p[2]))})
            except ValueError:
                pass
    return rows


def _as_model(srv: dict) -> dict:
    """A layout.json server -> the dict the supervisor and serve.sh use."""
    gp = [int(x) for x in (srv.get("gpus") if srv.get("gpus") is not None else [0])]
    m = {"role": srv["role"], "engine": srv.get("engine") or "vllm", "name": srv.get("name") or f"{srv.get('label') or srv['hf']} ({srv['role']})", "hf": srv["hf"],
         "gpu": ",".join(map(str, gp)), "gpus": gp, "tp": int(srv.get("tp") or len(gp)), "port": int(srv.get("port") or catalog.PORTS.get(srv["role"], 8003)),
         "util": f"{float(srv.get('util') or 0.9):.2f}", "ctx": int(srv.get("ctx") or 32768), "seqs": int(srv.get("seqs") or 8),
         "dtype": srv.get("dtype") or "float16", "kv_dtype": srv.get("kv_dtype") or "",
         "hf_overrides": srv.get("hf_overrides") or "", "kv_offload_gb": int(srv.get("kv_offload_gb") or 0),
         "tool_parser": srv.get("tool_parser", "qwen3_xml"),
         "reasoning_parser": srv.get("reasoning_parser", "qwen3"), "mm": bool(srv.get("mm", True)),
         "no_think": bool(srv.get("no_think", True)), "label": srv.get("label") or srv["hf"].split("/")[-1]}
    m["sig"] = "|".join(str(m[k]) for k in ("engine", "hf", "gpu", "tp", "util", "ctx", "seqs", "dtype", "kv_dtype", "hf_overrides", "kv_offload_gb", "tool_parser", "reasoning_parser", "mm"))
    return m


def default_servers(ok: list[dict]) -> list[dict]:
    """First boot: the catalog's default preset for this hardware (or SABHA_PRESET=<preset id or word>, e.g.
    dual9b | 27b | dual14b | balanced | architect | coder | fast | pair | cpu-9b, or SABHA_MODEL / SABHA_ROLE)."""
    want_role = (os.environ.get("SABHA_ROLE") or "").strip().lower()
    if want_role not in catalog.PORTS:
        want_role = ""
    want_model = (os.environ.get("SABHA_MODEL") or "").strip()
    if want_model and ok:
        role = want_role or "deep"
        m = catalog.entry(want_model) or {"hf": want_model, "label": want_model.split("/")[-1],
                                          "family": catalog.family_of(want_model), "weights_gib": 9.0,
                                          "kv_kib": 32, "min_sm": 75, "max_ctx": 32768}
        plan = catalog.plan_for(m, ok, 1.0)
        if plan["fits"] != "no":
            srv = catalog.server(role, m, plan, ok)
            env_ctx = os.environ.get("SABHA_DEEP_CTX" if role == "deep" else "SABHA_READER_CTX")
            if env_ctx:
                srv["ctx"] = int(env_ctx)
            return [srv]
    pre = catalog.presets(ok)
    pick = pre[0] if pre else None
    want = (os.environ.get("SABHA_PRESET") or "").strip().lower()
    if want in ("dual9b", "2x9b", "auto") and len(ok) < 2:
        want = ""  # older notebooks always set dual9b: on one GPU, a TPU or the CPU it means "pick for me"
    if want and pre:
        for p in pre:
            pid = (p.get("id") or "").lower()
            if (want in pid
                or (want in ("dual9b", "9b", "2x9b") and "9b" in pid and "4b" not in pid)
                or (want in ("27b", "strong") and "27b" in pid)
                or (want in ("dual14b", "14b", "coder") and "14b" in pid)
                or (want == "balanced" and "balanced" in pid)):
                pick = p
                break
    servers = [dict(x) for x in pick["servers"]] if pick else []
    # Single-GPU worker with an explicit complementary role (e.g. SABHA_ROLE=reader on Colab account #2)
    if want_role and len(servers) == 1:
        servers[0]["role"] = want_role
        servers[0]["port"] = catalog.PORTS.get(want_role, 8003)
        servers[0]["name"] = f"{servers[0].get('label') or servers[0]['hf'].split('/')[-1]} ({want_role})"
    for srv in servers:
        hf = os.environ.get("SABHA_DEEP_MODEL" if srv["role"] == "deep" else "SABHA_READER_MODEL")
        if hf and hf != srv["hf"] and srv.get("engine", "vllm") == "vllm":
            m = catalog.entry(hf) or {"hf": hf, "label": hf.split("/")[-1], "family": catalog.family_of(hf), "weights_gib": 9,
                                      "kv_kib": 32, "min_sm": 75, "max_ctx": 32768}
            srv.update({k: v for k, v in catalog.server(srv["role"], m, {"gpus": srv["gpus"], "tp": srv["tp"], "util": srv["util"],
                                                                          "ctx": srv["ctx"], "fits": "yes"}, ok).items()
                        if k not in ("gpus", "tp", "util", "port")})
        if srv["role"] == "reader" and len(ok) >= 2:
            srv["util"] = 0.85
        env_ctx = os.environ.get("SABHA_DEEP_CTX" if srv["role"] == "deep" else "SABHA_READER_CTX")
        if env_ctx:
            srv["ctx"] = int(env_ctx)
    return servers


def my_default(have: set) -> list[dict]:
    """The owner's default setup (Nirmana's "Make this the default"): <data>/default_layout.json, else
    config/default_layout.json in the GitHub repository from the settings or secrets. [] when none fits these GPUs."""
    doc = read_json(os.path.join(DATA, "default_layout.json"), None)
    if not doc:
        s = read_json(SETTINGS, {}) or {}
        repo, tok = s.get("git_repo") or os.environ.get("SABHA_GIT_REPO", ""), s.get("git_token") or os.environ.get("SABHA_GIT_TOKEN", "")
        if repo and tok:
            try:
                req = urllib.request.Request(f"https://api.github.com/repos/{repo}/contents/config/default_layout.json",
                                             headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github.raw",
                                                      "User-Agent": "sabha-box"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    doc = json.loads(r.read() or b"null")
            except Exception:  # noqa: BLE001 (no default saved yet, or offline: Sabha's preset)
                doc = None
    servers = [x for x in ((doc or {}).get("servers") or []) if isinstance(x, dict) and x.get("hf") and x.get("role")
               and set(x.get("gpus") if x.get("gpus") is not None else [0]) <= have] if isinstance(doc, dict) else []
    return servers


def layout(g: list[dict]) -> tuple[list[dict], str]:
    """(models to serve, problem). The saved layout (the app's Models panel) when it fits these GPUs, else the default."""
    if os.environ.get("SABHA_MODELS", "1") == "0" or box_mode() == "coordinator":
        return [], ""
    if os.environ.get("SABHA_FORCE_CPU") == "1":
        g = []
    # No GPU (a TPU or CPU runtime) and Kaggle's P100 are served by Ollama: see catalog.presets.
    ok = [x for x in g if x["mem_mb"] >= 14000]
    if g and not ok:
        return [], f"The GPU has {g[0]['mem_mb']} MB of memory; the models need a 15 GB card (a T4 or larger)."
    have = {x["index"] for x in ok}
    old_gpu = bool(ok) and min(catalog.gpu_sm(x["name"]) for x in ok) < 75

    def usable(x):  # a saved server that fits this hardware (vLLM needs a GPU it supports)
        gp = set(x.get("gpus") if x.get("gpus") is not None else [0])
        eng = x.get("engine") or "vllm"
        return (isinstance(x, dict) and x.get("hf") and x.get("role") and gp <= have
                and not (eng == "vllm" and (not ok or old_gpu)) and not (eng == "ollama" and not ok and gp))

    saved = [x for x in (read_json(LAYOUT, {}) or {}).get("servers") or [] if isinstance(x, dict) and usable(x)]
    mine = [] if saved else [x for x in my_default(have) if usable(x)]
    servers = saved or mine or default_servers(ok)
    if not servers:
        return [], "No model fits this box. Set SABHA_MODELS=0 to run the hub with models behind an API."
    if not saved and servers:
        write_json(LAYOUT, {"servers": servers, "ts": time.time(),
                            "by": "your default (Nirmana)" if mine else "default for " + (", ".join(x["name"] for x in ok) or "the CPU")})
    return [_as_model(x) for x in servers], ""


def where(m: dict) -> str:
    """'GPU 0', 'GPUs 0,1' or 'the CPU', for labels."""
    gp = m.get("gpus") or []
    return "the CPU" if not gp else ("GPU " if len(gp) == 1 else "GPUs ") + ",".join(map(str, gp))


def profile(g: list[dict], models: list[dict]) -> list[str]:
    """What this box is and what it serves, in plain lines for the notebook cell."""
    if os.environ.get("SABHA_FORCE_CPU") == "1":
        g = []
    ok = [x for x in g if x["mem_mb"] >= 14000]
    h = catalog.host_info(ok)
    plat = {"colab": "Colab", "kaggle": "Kaggle"}.get(h["platform"], "This machine")
    if g:
        count: dict[str, int] = {}
        for x in g:
            count[x["name"]] = count.get(x["name"], 0) + 1
        hw = ", ".join(f"{n}x {k} ({next(x['mem_mb'] for x in g if x['name'] == k) / 1024:.0f} GB, compute "
                       f"{catalog.gpu_sm(k) / 10:.1f})" for k, n in count.items())
    else:
        hw = "no GPU (" + ("a TPU runtime: the models run on its CPU cores" if h["accel"] == "tpu" else "a CPU runtime") + ")"
    lines = [f"Hardware: {plat} | {hw} | {h['ram_gb']:.0f} GB RAM | {h['cores']} CPU cores | {h['disk_gb']} GB disk free"]
    if any(m.get("engine") == "ollama" for m in models):
        why = ("vLLM has no kernels for this GPU's compute capability" if ok and min(catalog.gpu_sm(x["name"]) for x in ok) < 75
               else "SABHA_ENGINE=ollama" if ok else "no GPU, so the models run on the CPU: expect a few words per second")
        lines.append(f"Engine: Ollama, 4-bit GGUF ({why})")
    elif models:
        lines.append("Engine: vLLM (fast batched GPU serving)")
    for m in models:
        lines.append(f"  {m['role']:<7} {m['label']} | {m['ctx'] // 1024}k context | " + where(m))
    alts = [p["id"] for p in catalog.presets(ok, h)[1:]]
    if alts:
        lines.append("Other layouts that fit (SABHA_PRESET=<id> before Cell 1, or the app's Models panel): " + ", ".join(alts))
    return lines


# ---------------------------------------------------------------- up (the notebook cell)


def hub_link() -> str:
    m = re.search(r"^Sabha link: (\S+)", tail(os.path.join(LOGS, "hub.log"), 200000), re.M)
    return m.group(1) if m else ""


def box_uptime() -> float:
    """Seconds since the box booted (Kaggle's 12 h clock starts then), 0 when unknown or implausible."""
    try:
        up_s = float(open("/proc/uptime", encoding="utf-8").read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0
    return up_s if 0 < up_s < 12 * 3600 else 0.0


def session_start() -> float:
    try:
        return float(open(os.path.join(RUN, "session.started"), encoding="utf-8").read().strip())
    except (OSError, ValueError):
        return time.time()


def start_hub() -> str:
    """Start the hub and wait for its link (at most about 2.5 minutes, one retry if the tunnel fails)."""
    link = ""
    mode = box_mode()
    extra_flags = ["--worker"] if mode == "worker" else (["--coordinator"] if mode == "coordinator" else [])
    for attempt in (1, 2):
        left_h = max((session_start() + 12 * 3600 - time.time()) / 3600, 0.5)  # the app's countdown: what is left of 12 h
        pid = spawn([sys.executable, "-m", "sabha", "--host", "127.0.0.1", "--port", str(PORT), "--data", DATA,
                     "--tunnel", TUNNEL, "--session-hours", f"{left_h:.2f}", *extra_flags], os.path.join(LOGS, "hub.log"), fresh_log=True)
        for _ in range(75):
            time.sleep(1)
            link = hub_link()
            if link or not find(HUB_MARK):
                break
        if link and (TUNNEL == "none" or not link.startswith("http://127.0.0.1")):
            return link
        if attempt == 1 and link:  # the hub is up but the tunnel is not: one more try
            say("The tunnel did not come up. Trying once more...")
            kill_group(pid)
            time.sleep(2)
    return link


def _in_colab() -> bool:
    return any(k.startswith("COLAB_") for k in os.environ) or os.path.isdir("/content/sample_data")


def hw_status() -> str:
    """Clean one-line hardware readout for both GPU and CPU/TPU runtimes (never fails on CPU)."""
    g = gpus()
    if g:
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,memory.total", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            if out:
                return out
        except (OSError, subprocess.TimeoutExpired):
            pass
    # CPU / TPU readout from /proc (standard library only)
    cores = os.cpu_count() or 1
    load_s = ""
    try:
        la = open("/proc/loadavg", encoding="utf-8").read().split()[:3]
        load_s = f" | load {' '.join(la)}"
    except OSError:
        pass
    mem_s = ""
    try:
        mi = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                    mi[parts[0]] = int(parts[1]) / 2**20
        if "MemTotal:" in mi:
            used = max(0.0, mi["MemTotal:"] - mi.get("MemAvailable:", 0.0))
            mem_s = f" | RAM {used:.1f}/{mi['MemTotal:']:.1f} GB"
    except OSError:
        pass
    return f"CPU ({cores} cores){load_s}{mem_s}"


def ensure_hub_alive(quiet: bool = False) -> str:
    """Verify the hub & tunnel are still alive; if either died on CPU/GPU, revive them without touching models."""
    hub_pid = find(HUB_MARK)
    tunnel_dead = TUNNEL == "cloudflared" and bool(hub_pid) and not find("cloudflared tunnel")
    hub_unresponsive = False
    if hub_pid and not tunnel_dead:
        hub_unresponsive = True
        for attempt in range(3):
            try:
                http_json("GET", f"http://127.0.0.1:{PORT}/api/boot", token=get_token(), timeout=10)
                hub_unresponsive = False
                break
            except Exception:
                if attempt < 2:
                    time.sleep(3)
    if not hub_pid or tunnel_dead or hub_unresponsive:
        reason = "hub stopped" if not hub_pid else ("tunnel dropped" if tunnel_dead else "hub unresponsive")
        if not quiet:
            say(f"[keepalive] {reason} — restarting hub & tunnel (models keep running)...")
        if hub_pid:
            kill_group(hub_pid, 4.0)
        link = start_hub()
        if link:
            try:
                with open(os.path.join(DATA, "link.txt"), "w", encoding="utf-8") as f:
                    f.write(link + "\n")
            except OSError:
                pass
            if not quiet:
                say("[keepalive] Revived Sabha link: " + link)
        return link
    return hub_link()


def status_line() -> str:
    b = read_json(BOOT, {}) or {}
    bits = []
    for s in b.get("steps") or []:
        st = s.get("status")
        if s.get("id") == "tools" and st == "done":
            continue
        mins = f" {int((s.get('secs') or 0) // 60)} min" if st in ("running", "downloading", "starting") else ""
        bits.append(f"{s.get('short') or s.get('id')}: {st}{mins}")
    if b.get("note"):
        bits.append(b["note"][:100])
    tok = get_token()
    try:
        r = http_json("GET", f"http://127.0.0.1:{PORT}/api/research", token=tok, timeout=6)
        m = (r or {}).get("mission") or {}
        run = (r or {}).get("run") or {}
        if run.get("running") and m:
            st = m.get("stats") or {}
            bits.append(f"research: {st.get('cards', 0)} cards, {st.get('queued', 0)} queued")
    except Exception:
        if not find(HUB_MARK):
            bits.append("HUB NOT RUNNING (auto-restarting)")
    try:
        cx = http_json("GET", f"http://127.0.0.1:{PORT}/api/codex", token=tok, timeout=5)
        active_cx = [j for j in ((cx or {}).get("jobs") or []) if j.get("status") in ("running", "queued")]
        if active_cx:
            j0 = active_cx[0]
            c = j0.get("counts") or {}
            bits.append(f"codex: {len(active_cx)} running ({c.get('lines_done', 0)}/{c.get('lines_total', 0)} LOC)")
    except Exception:
        pass
    return " | ".join(bits) or "starting"


def install_colab_keepalive(interval_s: int | None = None) -> bool:
    """Install a non-blocking official Colab frontend<->kernel heartbeat (Web Worker + WakeLock + invokeFunction).

    Why this stops Colab CPU & GPU idle disconnects even after Cell 1 finishes:
      - Registers `sabha.keepalive` in the Python kernel via `google.colab.output.register_callback`.
      - Drives a 55 s ping from a Web Worker (resistant to Chrome background-tab timer throttling) that calls
        `google.colab.kernel.invokeFunction('sabha.keepalive', [], {})`, generating real frontend<->kernel RPCs
        without blocking the kernel so extra cells or MCP commands still run freely.
      - Requests Screen Wake Lock when supported and updates a compact live status bar in place.
    """
    if not _in_colab() or os.environ.get("SABHA_COLAB_WIDGET", "1") == "0":
        return False
    try:
        from google.colab import output as colab_output  # type: ignore
        from IPython.display import HTML, display  # type: ignore
    except Exception:
        return False

    beat_s = max(25, min(120, int(interval_s or os.environ.get("SABHA_COLAB_PING_S") or 55)))
    state = {"beats": 0}

    def _heartbeat():
        state["beats"] += 1
        # Self-heal hub/tunnel if dropped, every 2nd beat (~2 min)
        link = ensure_hub_alive(quiet=True) if state["beats"] % 2 == 0 else (hub_link() or "")
        return {
            "beats": state["beats"],
            "utc": time.strftime("%H:%M:%S UTC", time.gmtime()),
            "hw": hw_status(),
            "status": status_line(),
            "link": link,
        }

    try:
        colab_output.register_callback("sabha.keepalive", _heartbeat)
    except Exception:
        return False

    init_hw = hw_status().replace("&", "&amp;").replace("<", "&lt;")
    init_st = status_line().replace("&", "&amp;").replace("<", "&lt;")
    init_link = (hub_link() or "").replace('"', "&quot;")
    wid = f"sabha-ka-{os.getpid()}-{int(time.time())}"
    html = f"""
<div id="{wid}" style="font:12.5px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;padding:10px 13px;border-radius:10px;border:1px solid #2b2b34;background:#0e0e13;color:#e8e8ee;margin:6px 0">
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
    <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#3dd68c"></span>
    <strong>Sabha Anti-Idle Keepalive Active</strong>
    <span data-role="beat" style="color:#9c9ca8">every {beat_s}s · beat #0</span>
    <span data-role="wl" style="margin-left:auto;font-size:11px;color:#9c9ca8"></span>
  </div>
  <div data-role="hw" style="color:#a78bfa;margin-top:4px">{init_hw}</div>
  <div data-role="st" style="color:#d4d4dc;margin-top:2px">{init_st}</div>
  <div style="margin-top:5px">Open Sabha: <a data-role="lnk" href="{init_link}" target="_blank" rel="noopener" style="color:#52a9ff;word-break:break-all">{init_link or '(starting...)'}</a></div>
</div>
<script>
(() => {{
  const root = document.getElementById("{wid}");
  if (!root) return;
  if (window.__sabhaKeepaliveStop) {{ try {{ window.__sabhaKeepaliveStop(); }} catch (e) {{}} }}
  const q = (r) => root.querySelector('[data-role="' + r + '"]');
  let inFlight = false, wakeLock = null, dead = false;

  async function reqWakeLock() {{
    try {{
      if (!navigator.wakeLock || document.visibilityState !== 'visible') return;
      wakeLock = await navigator.wakeLock.request('screen');
      q('wl').textContent = 'wake-lock on';
      wakeLock.addEventListener('release', () => {{ q('wl').textContent = ''; }});
    }} catch (e) {{}}
  }}
  document.addEventListener('visibilitychange', () => {{ if (document.visibilityState === 'visible') reqWakeLock(); }});
  reqWakeLock();

  async function ping() {{
    if (dead || inFlight) return;
    if (!window.google || !google.colab || !google.colab.kernel) return;
    inFlight = true;
    try {{
      const res = await google.colab.kernel.invokeFunction('sabha.keepalive', [], {{}});
      const d = (res && res.data && res.data['application/json']) || {{}};
      if (d.utc) q('beat').textContent = 'every {beat_s}s · beat #' + (d.beats || 0) + ' · ' + d.utc;
      if (d.hw) q('hw').textContent = d.hw;
      if (d.status) q('st').textContent = d.status;
      if (d.link) {{ const a = q('lnk'); a.href = d.link; a.textContent = d.link; }}
    }} catch (e) {{
      q('beat').textContent = 'waiting for kernel... (' + new Date().toTimeString().slice(0, 8) + ')';
    }} finally {{
      inFlight = false;
    }}
  }}

  // Web Worker timer avoids Chrome background-tab setInterval throttling
  let worker = null, fallbackTimer = null;
  try {{
    const blob = new Blob(['setInterval(() => postMessage(1), {beat_s * 1000});'], {{ type: 'application/javascript' }});
    worker = new Worker(URL.createObjectURL(blob));
    worker.onmessage = () => ping();
  }} catch (e) {{
    fallbackTimer = setInterval(ping, {beat_s * 1000});
  }}
  setTimeout(ping, 4000);
  window.__sabhaKeepaliveStop = () => {{
    dead = true;
    if (worker) {{ worker.terminate(); worker = null; }}
    if (fallbackTimer) {{ clearInterval(fallbackTimer); fallbackTimer = null; }}
    if (wakeLock) {{ try {{ wakeLock.release(); }} catch (e) {{}} }}
  }};
}})();
</script>"""
    display(HTML(html))
    return True


def keepalive(once: bool = False) -> None:
    """Live CPU/GPU status dashboard + anti-idle heartbeat (safe to run anytime in Cell 2)."""
    try:
        from IPython.display import Pretty, display  # type: ignore
        in_nb = True
    except Exception:
        Pretty = None
        display = None
        in_nb = False

    if not once and os.environ.get("SABHA_KEEPALIVE", "1") != "0" and _in_colab():
        install_colab_keepalive()

    handle = None

    def show(beat_n: int = 0) -> None:
        nonlocal handle
        link = ensure_hub_alive(quiet=False) if beat_n > 0 else (hub_link() or "")
        text = "\n".join([
            f"=== Sabha [{time.strftime('%H:%M:%S UTC', time.gmtime())}] (beat #{beat_n}) ===",
            f"Hardware: {hw_status()}",
            f"Status:   {status_line()}",
            f"Open Sabha: {link or '(starting — run Cell 1 first)'}",
        ])
        if in_nb and display is not None and Pretty is not None:
            if handle is None:
                handle = display(Pretty(text), display_id=True)
            else:
                handle.update(Pretty(text))
        else:
            print(text, flush=True)

    show(0)
    if once or os.environ.get("SABHA_KEEPALIVE", "1") == "0":
        return
    until = session_start() + SESSION_S
    beat_s = max(20, int(os.environ.get("SABHA_BEAT_S") or BEAT_S))
    print(f"\nKeepalive running every {beat_s}s until {time.strftime('%H:%M', time.gmtime(until))} UTC "
          "(stopping this cell does NOT stop Sabha, Ollama, or your agents).", flush=True)
    n = 0
    try:
        while time.time() < until:
            time.sleep(beat_s)
            n += 1
            show(n)
    except KeyboardInterrupt:
        print("Keepalive loop paused. Sabha, models, and the Colab background heartbeat keep running.", flush=True)


def up() -> str:
    os.makedirs(LOGS, exist_ok=True)
    os.makedirs(RUN, exist_ok=True)
    g = gpus()
    got = import_secrets()  # first: a GitHub repo and token in the secrets bring the owner's default models
    models, problem = layout(g)
    if problem:
        say(problem)
        return ""
    if not find(HUB_MARK) and not find(SUP_MARK):  # nothing of ours is running: the session started when the box booted
        with open(os.path.join(RUN, "session.started"), "w", encoding="utf-8") as f:
            f.write(str(int(time.time() - box_uptime())))
        try:
            os.remove(BOOT)
        except OSError:
            pass
    say("Sabha box: " + (", ".join(f"GPU {x['index']} {x['name']}" for x in g) or "no GPU") +
        (" | models: " + ", ".join(m["name"] for m in models) if models else " | no model servers"))
    try:
        for line in profile(g, models):
            say(line)
    except Exception as e:  # never let the printout stop the boot
        say(f"(hardware summary unavailable: {type(e).__name__})")
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        say("Installing aiohttp (the hub's only dependency)...")
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "aiohttp>=3.9"], check=False)
    if got:
        say("Optional settings found: " + ", ".join(got))

    hub = find(HUB_MARK)
    dead_link = bool(hub) and TUNNEL != "none" and hub_link().startswith("http://127.0.0.1")  # the tunnel failed last time
    if hub and (os.environ.get("SABHA_NEW_LINK") == "1" or dead_link):
        say("Restarting the hub for a new link (models and research keep running)...")
        kill_group(hub)
        hub = 0
    if hub:
        link = hub_link()
        say("The hub is already running.")
    else:
        say("Starting the hub and the tunnel (about a minute)...")
        link = start_hub()
    if not link:
        say("The hub did not start. Log tail:\n" + tail(os.path.join(LOGS, "hub.log")))
        return ""
    with open(os.path.join(DATA, "link.txt"), "w", encoding="utf-8") as f:
        f.write(link + "\n")
    if link.startswith("http://127.0.0.1") and TUNNEL != "none":
        say("WARNING: no tunnel. This link works only on the box itself. Run the cell again in a minute.")

    mode = box_mode()
    if find(SUP_MARK):
        say("The box supervisor is already running.")
    else:
        spawn([sys.executable, os.path.join(APP, "sabha", "box.py"), "supervise"], os.path.join(LOGS, "boot.log"))
        if mode == "worker":
            say("Worker mode: skipping Node/dsh/Drive tools — installing vLLM and loading GPU models (~10-15 min cold, faster with cache).")
        elif mode == "coordinator":
            say("Coordinator mode: no local GPU needed — open the link and invite Kaggle/Colab worker boxes from Nirmana.")
        else:
            say("Setting up in the background: tools about 5 min, models ready about 15 to 20 min from now.")
    say("")
    if mode == "worker":
        say("Worker box link (local/relay): " + link)
        say("Joining team hub: " + (os.environ.get("SABHA_JOIN") or "").split("#")[0])
    else:
        say("Open Sabha:  " + link)
        say("Keep the link private: whoever has it controls this box. The app shows the setup progress.")
    say("")

    if _in_colab():
        if install_colab_keepalive():
            say("Colab anti-idle heartbeat installed (pings kernel every ~55s automatically, CPU & GPU safe).")

    if os.environ.get("SABHA_KEEPALIVE", "1") == "0":
        return link
    keepalive(once=False)
    return link


# ---------------------------------------------------------------- supervise (detached)


class Boot:
    """boot.json: what the app shows while the box comes up."""

    def __init__(self, g: list[dict], models: list[dict]):
        self.lock = threading.Lock()
        self.d = {"pid": os.getpid(), "started": time.time(), "stage": "setup", "ready": False, "note": "", "gpus": g,
                  "steps": [{"id": "tools", "short": "tools", "status": "running", "detail": "", "since": time.time(), "secs": 0,
                             "label": "Agent tools: Node 24, dsh" + (", vLLM" if any(m.get("engine") != "ollama" for m in models) else ""),
                             "expect_s": 300}] + [self._model_step(m) for m in models]}
        self.save()

    @staticmethod
    def _model_step(m: dict) -> dict:
        ollama = m.get("engine") == "ollama"
        return {"id": "model:" + m["role"], "short": m["role"], "label": f"{m['name']} on {where(m)}", "status": "waiting",
                "detail": "Ollama downloads and loads it" if ollama else "waits for the tools", "since": time.time(), "secs": 0,
                "expect_s": 300 if ollama else 600, "model": m["hf"], "port": m["port"]}

    def step(self, sid: str, **fields) -> None:
        with self.lock:
            for s in self.d["steps"]:
                if s["id"] == sid:
                    if "status" in fields and fields["status"] != s["status"]:
                        s["since"] = time.time()
                    s.update(fields)

    def get(self, sid: str) -> dict:
        return next((s for s in self.d["steps"] if s["id"] == sid), {})

    def ensure(self, m: dict) -> None:
        """A step for model m (a model switched in the app gets a fresh step; the old one is replaced)."""
        sid = "model:" + m["role"]
        with self.lock:
            fresh = self._model_step(m)
            for i, s in enumerate(self.d["steps"]):
                if s["id"] == sid:
                    if s.get("model") != m["hf"] or s.get("label") != fresh["label"]:
                        self.d["steps"][i] = fresh
                    return
            self.d["steps"].append(fresh)

    def drop(self, sid: str) -> None:
        with self.lock:
            self.d["steps"] = [s for s in self.d["steps"] if s["id"] != sid]

    def save(self) -> None:
        with self.lock:
            t = time.time()
            for s in self.d["steps"]:
                if s["status"] not in ("done", "ready", "failed"):
                    s["secs"] = int(t - s["since"])
            self.d["epoch"] = round(t, 1)
            self.d["ready"] = all(s["status"] in ("done", "ready") for s in self.d["steps"])
            if self.d["ready"]:
                self.d["stage"] = "ready"
            try:
                write_json(BOOT, self.d)
            except OSError:
                pass


def run_setup(boot: Boot, want_vllm: bool) -> bool:
    flags = ([] if want_vllm else ["--no-vllm"]) + (["--worker"] if box_mode() == "worker" else [])
    cmd = ["bash", os.path.join(APP, "scripts", "box_setup.sh"), *flags]
    last = ""
    with open(os.path.join(LOGS, "setup.log"), "a", encoding="utf-8") as logf:
        p = subprocess.Popen(cmd, cwd=APP, env=box_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            logf.write(line)
            logf.flush()
            line = line.strip()
            if line:
                last = line
                boot.step("tools", detail=re.sub(r"^\[setup [\d:]+\]\s*", "", line)[:160])
                boot.save()
        p.wait()
    ok = last.startswith("SETUP_OK")
    boot.step("tools", status="done" if ok else "failed", detail="installed" if ok else last[:200])
    boot.save()
    return ok


def cache_gb(hf: str) -> float:
    hf_home = os.environ.get("HF_HOME") or frozen_root_env().get("HF_HOME") or os.path.expanduser("~/.cache/huggingface")
    model_dir = os.path.join(hf_home, "hub", "models--" + hf.replace("/", "--"))
    seen = set()
    total = 0
    for sub in ("blobs", "snapshots"):
        root = os.path.join(model_dir, sub)
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                p = os.path.join(dirpath, name)
                try:
                    real = os.path.realpath(p)
                    if real in seen:
                        continue
                    seen.add(real)
                    total += os.path.getsize(real)
                except OSError:
                    pass
    return total / 2**30


def prefetch(boot: Boot, m: dict, done: threading.Event) -> None:
    """Download the weights with the notebook's own huggingface_hub while the tools install (best effort:
    vLLM downloads whatever is missing when it starts)."""
    sid = "model:" + m["role"]
    try:
        if model_up(m):
            return
        if m.get("engine") == "ollama":  # ollama_serve.sh pulls the GGUF itself (its log shows the progress)
            boot.step(sid, status="downloading", detail="Ollama downloads the weights when its server starts")
            return
        boot.step(sid, status="downloading", detail="downloading the weights")
        code = "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1])"
        with open(os.path.join(LOGS, f"fetch_{m['role']}.log"), "ab") as logf:
            p = subprocess.Popen([sys.executable, "-c", code, m["hf"]], env=box_env(), stdout=logf, stderr=subprocess.STDOUT)
            t0 = time.time()
            while p.poll() is None and time.time() - t0 < 1500:
                boot.step(sid, detail=f"downloading the weights: {cache_gb(m['hf']):.1f} GB so far")
                time.sleep(4)
            if p.poll() is None:
                p.kill()
        boot.step(sid, detail=f"weights on disk ({cache_gb(m['hf']):.1f} GB)" if p.returncode == 0
                  else "the model server will download the weights itself")
    except Exception as e:
        boot.step(sid, detail=f"download helper failed ({type(e).__name__}); the model server downloads the weights itself")
    finally:
        done.set()


def model_up(m: dict) -> bool:
    """The role answers. vLLM: its port is open (it opens once the model is loaded). Ollama: its port opens
    before the pull, so the role counts as up once ollama_serve.sh has pulled, warmed and named the model."""
    if m.get("engine") != "ollama":
        return port_up(m["port"])
    if not port_up(m["port"]):
        return False
    try:
        tags = http_json("GET", f"http://127.0.0.1:{m['port']}/api/tags", timeout=4) or {}
    except Exception:
        return False
    return any((x.get("name") or "").split(":")[0] == m["role"] for x in tags.get("models") or [])


def start_server(m: dict) -> None:
    role = m["role"]
    if find(f"serve.sh {role} ") or model_up(m):
        return
    if m.get("engine") == "ollama":
        spawn(["bash", os.path.join(APP, "scripts", "ollama_serve.sh"), role, str(m["port"]), m["hf"], str(m["ctx"]),
               m["gpu"] or "cpu"], os.path.join(LOGS, f"{role}.serve.log"), env=box_env())
        return
    env = box_env()
    env.update(SABHA_TOOL_PARSER=m.get("tool_parser") or "", SABHA_REASONING_PARSER=m.get("reasoning_parser") or "",
               SABHA_MM="1" if m.get("mm") else "0", SABHA_DTYPE=m.get("dtype") or "float16", SABHA_TP=str(m.get("tp") or 1),
               SABHA_KV_DTYPE=str(m.get("kv_dtype") or ""),
               SABHA_HF_OVERRIDES=str(m.get("hf_overrides") or ""),
               SABHA_KV_OFFLOAD_GB=str(int(m.get("kv_offload_gb") or 0)))
    spawn(["bash", os.path.join(APP, "sabha", "research", "serve.sh"), role, str(m["gpu"]), str(m["port"]), m["hf"],
           m["util"], str(m["ctx"]), str(m["seqs"])], os.path.join(LOGS, f"{role}.serve.log"), env=env)


def stop_server(role: str, port: int) -> None:
    """Stop the keep-alive loop and the vLLM server of a role, then wait until its port is free (at most ~60 s)."""
    pid = find(f"serve.sh {role} ")
    if pid:
        kill_group(pid, 2)
    subprocess.run(["bash", os.path.join(APP, "sabha", "research", "serve.sh"), "stop", role], check=False)
    subprocess.run(["bash", os.path.join(APP, "scripts", "ollama_serve.sh"), "stop", role], check=False)
    for _ in range(30):
        if not port_up(port):
            break
        time.sleep(2)
    time.sleep(4)  # the GPU memory of the old engine comes back a moment after the port closes


def last_log_line(role: str) -> str:
    """The newest line of the role's engine log (vLLM or Ollama), without colour codes and the
    "(APIServer pid=1) INFO 11-16 12:00:00 [x.py:1]" prefix."""
    logs = [os.path.join(LOGS, f"{role}.{e}.log") for e in ("vllm", "ollama")]
    newest = max(logs, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)
    for line in reversed(tail(newest, 3000).replace("\r", "\n").splitlines()):
        line = ANSI.sub("", line).strip()
        line = LOG_PREFIX.sub("", line).strip() or line
        if len(line) > 12:
            return line[:150]
    return ""


def register(models: list[dict], token: str) -> bool:
    """Models and a default crew in the hub. One hub entry per role (named '... (deep)', '... (reader)'); a model
    switched in the app patches its entry, so the crew keeps its seats. A role that is no longer served (one model
    for every role) points at the deep server instead, so agents seated on it keep working."""
    hub = f"http://127.0.0.1:{PORT}"
    state = http_json("GET", hub + "/api/state", token=token)
    entries = state.get("models") or []

    def mine(role):
        for x in entries:
            if (x.get("name") or "").endswith(f"({role})") or (x.get("served_name") == role and "box launcher" in (x.get("notes") or "")):
                return x
        return None

    ids = {}
    served = {m["role"]: m for m in models}
    for m in models:
        url = f"http://127.0.0.1:{m['port']}/v1"
        want = {"name": m["name"], "base_url": url, "served_name": m["role"], "context_window": m["ctx"],
                "extra_body": NO_THINK if m.get("no_think") else {},
                "notes": f"{m['hf']} on {'GPU ' + m['gpu'] if m.get('gpus') else 'the CPU'}"
                         f"{' (Ollama)' if m.get('engine') == 'ollama' else ''}, started by the box launcher"}
        x = mine(m["role"])
        if x is None:
            x = http_json("POST", hub + "/api/models", {"kind": "chat", **want}, token=token)
        elif any(x.get(k) != v for k, v in want.items()):
            x = http_json("PATCH", f"{hub}/api/models/{x['id']}", want, token=token)
        ids[m["role"]] = x["id"]
    deep = served.get("deep") or (models[0] if models else None)
    for role in ("deep", "reader"):
        if role in served or deep is None:
            continue
        x = mine(role)
        if x is not None:
            want = {"name": f"{deep['label']} (also {role})", "base_url": f"http://127.0.0.1:{deep['port']}/v1",
                    "served_name": deep["role"], "context_window": deep["ctx"], "extra_body": NO_THINK if deep.get("no_think") else {},
                    "notes": f"{role} role served by the {deep['role']} server ({deep['hf']}), started by the box launcher"}
            if any(x.get(k) != v for k, v in want.items()):
                http_json("PATCH", f"{hub}/api/models/{x['id']}", want, token=token)
            ids[role] = x["id"]
    if ids and not state.get("agents") and box_mode() != "worker":
        for name, role, want, hue, persona in CREW:
            mid = ids.get(want) or next(iter(ids.values()))
            http_json("POST", hub + "/api/agents", {"name": name, "role": role, "model_id": mid, "harness": "dsh",
                                                   "hue": hue, "persona": persona}, token=token)
    return True


def supervise() -> int:
    os.makedirs(LOGS, exist_ok=True)
    os.makedirs(RUN, exist_ok=True)
    if find(SUP_MARK):
        say("a supervisor is already running")
        return 0
    token = get_token()
    g = gpus()
    models, problem = layout(g)
    boot = Boot(g, models)
    if problem:
        boot.d["note"] = problem
    say(f"[boot] gpus {g} models {[m['role'] + '=' + m['hf'] for m in models]}")

    fetched: dict[str, threading.Event] = {}
    hf_fetch: dict[str, tuple[str, threading.Event]] = {}

    def fetch(m: dict) -> None:
        ev = threading.Event()
        fetched[m["role"]] = ev
        prior = hf_fetch.get(m["hf"])
        if prior and not prior[1].is_set():
            lead_role, lead_ev = prior
            def wait_shared() -> None:
                sid = "model:" + m["role"]
                if not model_up(m):
                    boot.step(sid, status="downloading", detail=f"sharing weight download with {lead_role}")
                    lead_ev.wait(1500)
                    boot.step(sid, detail=f"weights on disk ({cache_gb(m['hf']):.1f} GB)")
                ev.set()
            threading.Thread(target=wait_shared, daemon=True).start()
            return
        hf_fetch[m["hf"]] = (m["role"], ev)
        threading.Thread(target=prefetch, args=(boot, m, ev), daemon=True).start()

    for m in models:
        fetch(m)
    setup_ok: list[bool] = []
    want_vllm = any(m["engine"] == "vllm" for m in models)
    threading.Thread(target=lambda: setup_ok.append(run_setup(boot, want_vllm)), daemon=True).start()

    registered, launched, t_end = False, {}, time.time() + 12 * 3600  # launched: role -> signature of what runs
    layout_mtime = os.path.getmtime(LAYOUT) if os.path.exists(LAYOUT) else 0
    last_hub_check = time.time()
    while time.time() < t_end:
        if time.time() - last_hub_check >= 30:
            last_hub_check = time.time()
            try:
                ensure_hub_alive(quiet=False)
            except Exception as e:
                say(f"[boot] hub watchdog check error: {type(e).__name__}: {str(e)[:120]}")
        mt = os.path.getmtime(LAYOUT) if os.path.exists(LAYOUT) else 0
        if mt != layout_mtime:  # the app's Models panel switched a model: apply it live
            layout_mtime = mt
            new, problem = layout(g)
            if not problem:
                old = {m["role"]: m for m in models}
                now_roles = {m["role"] for m in new}
                for role, m in old.items():
                    nm = next((x for x in new if x["role"] == role), None)
                    if nm is None or nm["sig"] != m["sig"]:
                        say(f"[boot] switching {role}: {m['hf']} -> {nm['hf'] if nm else '(none)'}")
                        stop_server(role, m["port"])
                        launched.pop(role, None)
                        if nm is None:
                            boot.drop("model:" + role)
                for m in new:
                    if m["role"] not in old or old[m["role"]]["sig"] != m["sig"]:
                        boot.ensure(m)
                        fetch(m)
                models = new
                boot.d["ready"] = False
                boot.d["stage"] = "models"
                registered = False
                say(f"[boot] layout now {[m['role'] + '=' + m['hf'] for m in models]} (roles {sorted(now_roles)})")
        if not registered:
            try:
                registered = register(models, token)
                say("[boot] models and crew registered in the hub")
            except Exception as e:
                say(f"[boot] hub not ready for registration: {type(e).__name__}: {str(e)[:120]}")
        if setup_ok and not setup_ok[0]:
            boot.d["stage"] = "failed"
            boot.d["note"] = "The tools did not install. Run the notebook cell again to retry. Details: " + boot.get("tools").get("detail", "")
            for m in models:
                if not model_up(m):
                    boot.step("model:" + m["role"], status="failed", detail="the tools did not install")
            boot.save()
            say("[boot] setup failed: " + boot.get("tools").get("detail", ""))
            return 1
        for m in models:
            sid, role = "model:" + m["role"], m["role"]
            if model_up(m) and launched.get(role) in (None, m["sig"]):
                if boot.get(sid).get("status") != "ready":
                    boot.step(sid, status="ready", detail="ready")
                    say(f"[boot] {role} is ready ({m['hf']})")
                launched.setdefault(role, m["sig"])
                continue
            if (m["engine"] == "vllm" and not setup_ok) or not fetched.get(role, threading.Event()).is_set():
                continue  # Ollama needs none of the tools: it starts while they install
            if role not in launched or not find(f"serve.sh {role} "):
                if role not in launched and any(o is not m and set(o["gpus"]) & set(m["gpus"]) and o["role"] in launched
                                                and not model_up(o) for o in models):
                    continue  # two servers on one GPU: the second starts after the first is up (both profile memory)
                start_server(m)
                launched[role] = m["sig"]
                boot.step(sid, status="starting", detail="starting the model server")
                boot.d["stage"] = "models"
                continue
            was_ready = boot.get(sid).get("status") == "ready"
            boot.step(sid, status="starting", detail=("stopped answering; restarting. " if was_ready else "") +
                      (last_log_line(role) or "loading the weights, then warming up (about 10 min the first time)"))
        boot.save()
        time.sleep(5 if not boot.d["ready"] else 15)
    return 0


# ---------------------------------------------------------------- status / stop


def stop() -> None:
    for name, marker in (("supervisor", SUP_MARK), ("hub", HUB_MARK), ("voice", "sabha/voice_server.py")):
        pid = find(marker)
        if pid:
            kill_group(pid)
            say(f"stopped the {name}")
    roles = {"deep", "reader", "s1"} | {f"m{i}" for i in range(3, 10)}
    for s in (read_json(LAYOUT, {}) or {}).get("servers") or []:
        if isinstance(s, dict) and s.get("role"):
            roles.add(str(s["role"]))
    for role in sorted(roles):
        pid = find(f"serve.sh {role} ")
        if pid:
            kill_group(pid, 2)
        subprocess.run(["bash", os.path.join(APP, "sabha", "research", "serve.sh"), "stop", role], check=False)
        subprocess.run(["bash", os.path.join(APP, "scripts", "llamacpp_serve.sh"), "stop", role], check=False)
        subprocess.run(["bash", os.path.join(APP, "scripts", "ollama_serve.sh"), "stop", role], check=False)
    say("stopped the model servers. A research run, if any, is stopped from the app (or it ends on its own).")


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "up"
    if cmd == "up":
        return 0 if up() else 1
    if cmd == "supervise":
        return supervise()
    if cmd == "status":
        say(status_line())
        say("Open Sabha:  " + (hub_link() or "(no link yet)"))
        return 0
    if cmd == "stop":
        stop()
        return 0
    if cmd == "update":  # box.py update [models] [hub]: what POST /api/box/update runs after its git pull
        want = set(argv[2:])
        time.sleep(2)  # the hub answers the request first
        if "models" in want:  # the supervisor relaunches each server with the new serve.sh within seconds
            for m in layout(gpus())[0]:
                say(f"update: restarting the {m['role']} server")
                stop_server(m["role"], m["port"])
        if "hub" in want:  # a new hub process on the new code; linked boxes and the hub find each other again by themselves
            os.environ.update(SABHA_NEW_LINK="1", SABHA_KEEPALIVE="0")
            up()
        return 0
    say(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
