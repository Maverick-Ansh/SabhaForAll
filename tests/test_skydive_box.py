"""Unit tests for Sabha Skydive box boot, catalog preset, supervisor script, and secret isolation.

Runs offline with mocks (no GPU, no network):
  python -m pytest -q tests/test_skydive_box.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import types
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sabha import box, catalog  # noqa: E402

T4_2X = [
    {"index": 0, "name": "Tesla T4", "mem_mb": 15360},
    {"index": 1, "name": "Tesla T4", "mem_mb": 15360},
]
T4_1X = [{"index": 0, "name": "Tesla T4", "mem_mb": 15360}]
L4_1X = [{"index": 0, "name": "NVIDIA L4", "mem_mb": 23034}]
GIB = 2 ** 30


@pytest.fixture(autouse=True)
def clean_skydive_env(monkeypatch, tmp_path):
    """Isolate environment variables and box paths per test."""
    for key in (
        "SABHA_PRESET",
        "SKYDIVE",
        "SKYDIVE_ROOT",
        "SKYDIVE_KEY",
        "SKYDIVE_KEY_PRESENT",
        "SKYDIVE_MODEL",
        "SKYDIVE_MODEL_REPO",
        "SKYDIVE_MODEL_FILE",
        "SKYDIVE_MMPROJ_FILE",
        "SKYDIVE_MODEL_MMPROJ",
        "SKYDIVE_MODEL_URL",
        "SKYDIVE_MODEL_NAME",
        "SABHA_MODELS",
        "SABHA_MODE",
        "SABHA_JOIN",
        "SABHA_FORCE_CPU",
        "SABHA_ENGINE",
        "SABHA_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    data = tmp_path / "sabha_data"
    logs = data / "logs"
    run = data / "run"
    logs.mkdir(parents=True, exist_ok=True)
    run.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(box, "DATA", str(data))
    monkeypatch.setattr(box, "LOGS", str(logs))
    monkeypatch.setattr(box, "RUN", str(run))
    monkeypatch.setattr(box, "BOOT", str(data / "boot.json"))
    monkeypatch.setattr(box, "SETTINGS", str(data / "settings.json"))
    monkeypatch.setattr(box, "LAYOUT", str(run / "layout.json"))
    monkeypatch.setattr(box, "NOTIFY", str(data / "notify.json"))
    monkeypatch.setattr(box, "PERSONAL", str(data / "personal" / "personal.json"))
    monkeypatch.setenv("SABHA_TOKEN", "test-sabha-token")


# ---------------------------------------------------------------- preset detection & exclusivity


def test_preset_detection(monkeypatch):
    assert not box.is_skydive()

    monkeypatch.setenv("SABHA_PRESET", "dual9b")
    assert not box.is_skydive()

    monkeypatch.setenv("SABHA_PRESET", "skydive")
    assert box.is_skydive()

    monkeypatch.setenv("SABHA_PRESET", "SKYDIVE")
    assert box.is_skydive()

    monkeypatch.delenv("SABHA_PRESET")
    monkeypatch.setenv("SKYDIVE", "1")
    assert box.is_skydive()

    monkeypatch.setenv("SKYDIVE", "0")
    assert not box.is_skydive()


def test_exclusivity_no_vllm_servers_planned(monkeypatch):
    # Pre-seed a saved vLLM layout to prove Skydive ignores it and never overwrites it.
    saved_vllm = {
        "servers": [{
            "role": "deep",
            "engine": "vllm",
            "hf": "cyankiwi/Qwen3.5-9B-AWQ-4bit",
            "gpus": [0],
            "port": 8001,
        }]
    }
    box.write_json(box.LAYOUT, saved_vllm)

    monkeypatch.setenv("SABHA_PRESET", "skydive")
    models, problem = box.layout(T4_2X)
    assert problem == ""
    assert len(models) == 1
    m = models[0]
    assert m["engine"] == "llamacpp"
    assert m["role"] == "holo4"
    assert m["port"] == 8090
    assert m["name"] == "Holo4 (Skydive)"
    assert not any(x["engine"] == "vllm" for x in models)
    # Normal layout.json stayed untouched.
    assert box.read_json(box.LAYOUT) == saved_vllm


def test_non_skydive_preset_unchanged():
    models, problem = box.layout(T4_2X)
    assert problem == ""
    assert len(models) == 2
    assert all(m["engine"] == "vllm" for m in models)
    assert {m["role"] for m in models} == {"deep", "reader"}


def test_skydive_requires_gpu(monkeypatch):
    monkeypatch.setenv("SABHA_PRESET", "skydive")
    models, problem = box.layout([])
    assert models == []
    assert "GPU" in problem


def test_supervise_dispatches_exclusively_to_skydive(monkeypatch):
    monkeypatch.setenv("SKYDIVE", "1")
    called = []
    monkeypatch.setattr(box, "supervise_skydive", lambda: (called.append("skydive"), 0)[1])
    monkeypatch.setattr(box, "run_setup", lambda *a, **k: pytest.fail("vLLM run_setup must not run in Skydive mode"))
    monkeypatch.setattr(box, "start_server", lambda *a, **k: pytest.fail("vLLM start_server must not run in Skydive mode"))
    assert box.supervise() == 0
    assert called == ["skydive"]


# ---------------------------------------------------------------- scratch root fallback


def test_scratch_root_primary_ok(monkeypatch, tmp_path):
    primary = str(tmp_path / "skydive_primary")
    monkeypatch.setenv("SKYDIVE_ROOT", primary)
    with mock.patch.object(box.shutil, "disk_usage", return_value=types.SimpleNamespace(total=50 * GIB, used=10 * GIB, free=40 * GIB)):
        assert box.skydive_root() == primary


def test_scratch_root_fallback_when_primary_low_space(monkeypatch, tmp_path):
    primary = str(tmp_path / "low_space")
    monkeypatch.setenv("SKYDIVE_ROOT", primary)

    def fake_writable(path: str) -> bool:
        return True

    def fake_usage(path: str):
        if os.path.normpath(path) == os.path.normpath(primary):
            return types.SimpleNamespace(total=30 * GIB, used=20 * GIB, free=10 * GIB)
        return types.SimpleNamespace(total=80 * GIB, used=20 * GIB, free=60 * GIB)

    monkeypatch.setattr(box, "_writable", fake_writable)
    monkeypatch.setattr(box.shutil, "disk_usage", fake_usage)
    assert box.skydive_root() == "/kaggle/working/skydive"


def test_scratch_root_fallback_when_primary_unwritable(monkeypatch, tmp_path):
    primary = str(tmp_path / "ro_primary")
    monkeypatch.setenv("SKYDIVE_ROOT", primary)

    def fake_writable(path: str) -> bool:
        return os.path.normpath(path) != os.path.normpath(primary)

    monkeypatch.setattr(box, "_writable", fake_writable)
    monkeypatch.setattr(
        box.shutil,
        "disk_usage",
        lambda _p: types.SimpleNamespace(total=80 * GIB, used=10 * GIB, free=70 * GIB),
    )
    assert box.skydive_root() == "/kaggle/working/skydive"


def test_scratch_root_fails_clearly_when_neither_has_space(monkeypatch, tmp_path):
    primary = str(tmp_path / "tiny_primary")
    monkeypatch.setenv("SKYDIVE_ROOT", primary)
    monkeypatch.setattr(box, "_writable", lambda _p: True)
    monkeypatch.setattr(
        box.shutil,
        "disk_usage",
        lambda _p: types.SimpleNamespace(total=20 * GIB, used=15 * GIB, free=5 * GIB),
    )
    with pytest.raises(RuntimeError) as exc:
        box.skydive_root()
    msg = str(exc.value)
    assert "25 GB" in msg
    assert primary in msg
    assert "/kaggle/working/skydive" in msg


# ---------------------------------------------------------------- llama.cpp build reuse vs build command


def test_llama_build_reuse_skips_clone_and_cmake(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    bin_path = Path(box.llama_server_bin(root))
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text("#!/bin/sh\necho version\n", encoding="utf-8")

    monkeypatch.setattr(box, "llama_server_usable", lambda p: p == str(bin_path))
    monkeypatch.setattr(box.subprocess, "Popen", lambda *a, **k: pytest.fail("should reuse existing llama-server"))

    got = box.ensure_llama_server(None, root, T4_2X)
    assert got == str(bin_path)


def test_llama_build_commands_and_execution(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    os.makedirs(root, exist_ok=True)
    bin_path = box.llama_server_bin(root)

    # Simulate nvidia-smi not available so cuda_arch falls back to GPU name (Tesla T4 -> 75).
    monkeypatch.setattr(box.subprocess, "run", mock.Mock(side_effect=OSError("no nvidia-smi")))
    assert box.cuda_arch(T4_2X) == "75"
    assert box.cuda_arch(L4_1X) == "89"

    ran_cmds: list[tuple[list[str], str]] = []
    usable_calls = [0]

    def fake_usable(p: str) -> bool:
        usable_calls[0] += 1
        return usable_calls[0] > 1 and p == bin_path

    class FakeProc:
        def __init__(self, args, cwd, **_kw):
            ran_cmds.append((list(args), cwd))
            self.stdout = io.StringIO("[1/10] Building llama-server\n")
            if args[:2] == ["cmake", "--build"]:
                Path(bin_path).parent.mkdir(parents=True, exist_ok=True)
                Path(bin_path).write_text("bin", encoding="utf-8")

        def wait(self):
            return 0

    monkeypatch.setattr(box, "llama_server_usable", fake_usable)
    monkeypatch.setattr(box, "prebuilt_llama", lambda boot, root: None)  # the release is not usable: build
    monkeypatch.setattr(box.shutil, "which", lambda name: "/usr/bin/ninja" if name == "ninja" else None)
    monkeypatch.setattr(box.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(box.os, "cpu_count", lambda: 4)

    got = box.ensure_llama_server(None, root, T4_2X)
    assert got == bin_path
    assert len(ran_cmds) == 3

    clone_cmd, clone_cwd = ran_cmds[0]
    cfg_cmd, cfg_cwd = ran_cmds[1]
    build_cmd, build_cwd = ran_cmds[2]

    assert clone_cmd == ["git", "clone", "--depth", "1", "https://github.com/ggml-org/llama.cpp.git", os.path.join(root, "llama.cpp")]
    assert clone_cwd == root
    assert cfg_cmd == [
        "cmake", "-B", "build", "-G", "Ninja",
        "-DGGML_CUDA=ON", "-DGGML_CUDA_NO_VMM=ON",
        "-DCMAKE_CUDA_ARCHITECTURES=75",
        "-DLLAMA_CURL=OFF", "-DLLAMA_BUILD_TESTS=OFF",
        "-DCMAKE_BUILD_TYPE=Release",
    ]
    assert cfg_cwd == os.path.join(root, "llama.cpp")
    assert build_cmd == ["cmake", "--build", "build", "-j4", "--target", "llama-server"]
    assert build_cwd == os.path.join(root, "llama.cpp")


# ---------------------------------------------------------------- model selection & download skip


def test_model_selection_2gpu_vs_1gpu_and_overrides(monkeypatch):
    # 2x T4 default -> Holo4-27B
    s2 = box.skydive_model_spec(T4_2X)
    assert s2["repo"] == "Hcompany/Holo4-27B-GGUF"
    assert s2["file"] == "q4_k_m.gguf"
    assert s2["mmproj"] == "mmproj.f16.gguf"

    # 2x T4 with SKYDIVE_MODEL=holo4-35b-a3b -> Holo4-35B-A3B
    monkeypatch.setenv("SKYDIVE_MODEL", "holo4-35b-a3b")
    s35 = box.skydive_model_spec(T4_2X)
    assert s35["repo"] == "Hcompany/Holo4-35B-A3B-GGUF"
    assert s35["file"] == "q4_k_m.gguf"
    assert s35["mmproj"] == "mmproj.f16.gguf"
    monkeypatch.delenv("SKYDIVE_MODEL")

    # 1x T4 (15-16 GB GPU) default -> Holo-3.1-9B Q8_0
    s1 = box.skydive_model_spec(T4_1X)
    assert s1["repo"] == "mradermacher/Holo-3.1-9B-GGUF"
    assert s1["file"] == "Holo-3.1-9B.Q8_0.gguf"
    assert s1["mmproj"] == "Holo-3.1-9B.mmproj-f16.gguf"

    # Explicit repo/file overrides
    monkeypatch.setenv("SKYDIVE_MODEL_REPO", "custom/MyHolo-GGUF")
    monkeypatch.setenv("SKYDIVE_MODEL_FILE", "custom.gguf")
    monkeypatch.setenv("SKYDIVE_MMPROJ_FILE", "custom-mmproj.gguf")
    sc = box.skydive_model_spec(T4_2X)
    assert sc["repo"] == "custom/MyHolo-GGUF"
    assert sc["file"] == "custom.gguf"
    assert sc["mmproj"] == "custom-mmproj.gguf"


def test_download_skips_when_present_with_right_size(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    spec = catalog.skydive_model_spec(T4_2X)
    dest = Path(root) / "models" / spec["name"]
    dest.mkdir(parents=True, exist_ok=True)
    (dest / spec["file"]).write_bytes(b"A" * 1234)
    (dest / spec["mmproj"]).write_bytes(b"B" * 567)

    monkeypatch.setattr(box, "skydive_expected_sizes", lambda repo, files, token="": {spec["file"]: 1234, spec["mmproj"]: 567})

    downloads = []
    fake_hf = types.SimpleNamespace(hf_hub_download=lambda **kw: downloads.append(kw))
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    gguf, mmproj = box.download_skydive_model(None, root, spec)
    assert gguf == str(dest / spec["file"])
    assert mmproj == str(dest / spec["mmproj"])
    assert downloads == []  # both skipped!

    # Now corrupt mmproj size -> only mmproj should be re-downloaded.
    (dest / spec["mmproj"]).write_bytes(b"short")

    def fake_pull(repo_id, filename, local_dir, token=None):
        downloads.append(filename)
        (Path(local_dir) / filename).write_bytes(b"B" * 567)
        return str(Path(local_dir) / filename)

    monkeypatch.setitem(sys.modules, "huggingface_hub", types.SimpleNamespace(hf_hub_download=fake_pull))
    box.download_skydive_model(None, root, spec)
    assert downloads == [spec["mmproj"]]


# ---------------------------------------------------------------- supervisor command line & health


def test_supervisor_llama_command_line_2gpu_and_1gpu():
    cmd2 = box.skydive_llama_cmd("/tmp/skydive/llama.cpp/build/bin/llama-server", "/m/q4_k_m.gguf", "/m/mmproj.f16.gguf", ngpus=2)
    assert cmd2 == [
        "/tmp/skydive/llama.cpp/build/bin/llama-server",
        "-m", "/m/q4_k_m.gguf",
        "--mmproj", "/m/mmproj.f16.gguf",
        "--alias", "holo4",
        "--host", "127.0.0.1",
        "--port", "8090",
        "-ngl", "999",
        "--split-mode", "layer",
        "--tensor-split", "1,1",
        "-c", "32768",
        "-np", "1",
        "-fa", "on",
        "--jinja",
        "--reasoning-format", "deepseek",
        "--image-min-tokens", "1024",
        "--metrics",
    ]

    cmd1 = box.skydive_llama_cmd("/tmp/skydive/llama.cpp/build/bin/llama-server", "/m/9b.gguf", "/m/9b-mmproj.gguf", ngpus=1)
    assert cmd1 == [
        "/tmp/skydive/llama.cpp/build/bin/llama-server",
        "-m", "/m/9b.gguf",
        "--mmproj", "/m/9b-mmproj.gguf",
        "--alias", "holo4",
        "--host", "127.0.0.1",
        "--port", "8090",
        "-ngl", "999",
        "-c", "32768",
        "-np", "1",
        "-fa", "on",
        "--jinja",
        "--reasoning-format", "deepseek",
        "--image-min-tokens", "1024",
        "--metrics",
    ]
    assert "--split-mode" not in cmd1
    assert "--tensor-split" not in cmd1


def test_skydive_serve_script_contract():
    script_path = ROOT / "scripts" / "skydive_serve.sh"
    raw = script_path.read_bytes()
    assert b"\r\n" not in raw, "skydive_serve.sh must use LF line endings for Linux"
    text = raw.decode("utf-8")
    for required in (
        "flock -n 9",
        '"${1:-}" = "stop"',
        "kill -TERM -- -",
        "kill -9 -- -",
        "--mmproj",
        "--alias",
        "--host 127.0.0.1",
        "--port",
        "-ngl 999",
        "--split-mode layer",
        "--tensor-split",
        "-c \"$CTX\"",
        "-np \"$SLOTS\"",
        "-fa on",
        "--jinja",
        "--reasoning-format deepseek",
        "--metrics",
        "/health",
        '"status"',
        "BACKOFF=",
    ):
        assert required in text, f"missing {required!r} in scripts/skydive_serve.sh"


def test_skydive_health_checks_200_and_status_ok():
    resp_state = {"code": 503, "body": b'{"error":{"code":503,"message":"Loading model"}}'}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(resp_state["code"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(resp_state["body"])

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 503 loading -> False
        assert box.skydive_health(port) is False

        # 200 without status=="ok" (open port alone is NOT enough) -> False
        resp_state["code"] = 200
        resp_state["body"] = b'{"status":"loading model"}'
        assert box.skydive_health(port) is False

        resp_state["body"] = b"not json"
        assert box.skydive_health(port) is False

        # 200 with status=="ok" -> True
        resp_state["body"] = b'{"status":"ok"}'
        assert box.skydive_health(port) is True
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- model registration & secret hygiene


def test_register_skydive_registers_model_without_crew(monkeypatch):
    calls: list[tuple[str, str, object]] = []

    def fake_http(method, url, body=None, token="", timeout=8):
        calls.append((method, url, body))
        if method == "GET":
            return {"models": [], "agents": []}
        return {"id": "m_holo4", **(body or {})}

    monkeypatch.setattr(box, "http_json", fake_http)
    spec = catalog.skydive_model_spec(T4_2X)
    assert box.register_skydive(spec, token="tok") is True

    post_calls = [(u, b) for m, u, b in calls if m == "POST"]
    assert len(post_calls) == 1
    url, body = post_calls[0]
    assert url.endswith("/api/models")
    assert body["name"] == "Holo4 (Skydive)"
    assert body["base_url"] == "http://127.0.0.1:8090/v1"
    assert body["served_name"] == "holo4"
    assert body["kind"] == "chat"
    # Never creates /api/agents crew in Skydive mode.
    assert not any("/api/agents" in u for _, u, _ in calls)


def test_skydive_secret_isolation_and_missing_key_status(monkeypatch, capsys):
    canary = "a1b2c3d4" * 8
    monkeypatch.setenv("SABHA_PRESET", "skydive")
    monkeypatch.setenv("SKYDIVE_KEY", canary)

    # Non-hub env must NEVER carry SKYDIVE_KEY.
    child_env = box.box_env()
    assert "SKYDIVE_KEY" not in child_env
    assert canary not in json.dumps(child_env)
    assert child_env.get("SKYDIVE_KEY_PRESENT") == "1"

    # Hub env carries SKYDIVE_KEY + model URL/name.
    h_env = box.hub_env()
    assert h_env.get("SKYDIVE_KEY") == canary
    assert h_env.get("SKYDIVE_MODEL_URL") == "http://127.0.0.1:8090/v1"
    assert h_env.get("SKYDIVE_MODEL_NAME") == "holo4"

    # Verify start_hub passes SKYDIVE_KEY only in env, NEVER in argv, logs, or settings.
    spawned: list[tuple[list[str], str, dict]] = []

    def fake_spawn(args, log, env=None, fresh_log=False):
        spawned.append((list(args), log, dict(env or {})))
        return 4242

    monkeypatch.setattr(box, "spawn", fake_spawn)
    monkeypatch.setattr(box, "hub_link", lambda: "https://example.trycloudflare.com/#token=abc")
    monkeypatch.setattr(box, "find", lambda _m: 0)
    monkeypatch.setattr(box.time, "sleep", lambda _s: None)
    link = box.start_hub()
    assert link.startswith("https://")
    assert len(spawned) == 1
    argv, _log, env = spawned[0]
    assert canary not in " ".join(argv)
    assert env.get("SKYDIVE_KEY") == canary
    assert canary not in capsys.readouterr().out
    assert not os.path.exists(box.SETTINGS) or canary not in Path(box.SETTINGS).read_text(encoding="utf-8")

    # Missing SKYDIVE_KEY: boot still works, status line reports clear pairing instruction.
    monkeypatch.delenv("SKYDIVE_KEY")
    monkeypatch.delenv("SKYDIVE_KEY_PRESENT", raising=False)
    monkeypatch.setattr(box, "secret", lambda _n: "")
    monkeypatch.setattr(box, "http_json", mock.Mock(side_effect=OSError("offline")))
    monkeypatch.setattr(box, "find", lambda _m: 1234)
    st = box.status_line()
    assert "Skydive: add the SKYDIVE_KEY secret to pair your laptop" in st


def test_kaggle_notebook_valid_and_has_skydive_support():
    nb = json.loads((ROOT / "kaggle" / "sabha_kaggle.ipynb").read_text(encoding="utf-8"))
    sources = ["".join(c.get("source") or []) for c in nb["cells"]]
    joined = "\n".join(sources)
    assert 'BRANCH = os.environ.get("SABHA_BRANCH") or "main"' in joined
    assert 'SABHA_PRESET' in joined and 'skydive' in joined
    assert 'SKYDIVE_KEY' in joined
    assert 'skydive_sabha' in joined


def test_requirements_includes_cryptography():
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "cryptography" in req


# ---------------------------------------------------------------- pinned llama.cpp release (preferred over building)


def _tar_gz(members: dict[str, bytes]) -> bytes:
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _release(monkeypatch, tmp_path, *, devices="  CUDA0: Tesla T4 (14911 MiB)\n  CUDA1: Tesla T4 (14911 MiB)\n",
             corrupt=False, evil=False):
    import hashlib

    llama_dir, cudart_dir = (f"llama-{box.SKYDIVE_LLAMA_RELEASE}",
                             f"cudart-llama-{box.SKYDIVE_LLAMA_RELEASE}-bin-ubuntu-cuda-12.8-x64")
    archives = {
        f"llama-{box.SKYDIVE_LLAMA_RELEASE}-bin-ubuntu-cuda-12.8-x64.tar.gz":
            _tar_gz({f"{llama_dir}/llama-server": b"#!/bin/sh\n", f"{llama_dir}/libggml-cuda.so": b"so",
                     **({"../escape.txt": b"x"} if evil else {})}),
        f"cudart-llama-{box.SKYDIVE_LLAMA_RELEASE}-bin-ubuntu-cuda-12.8-x64.tar.gz":
            _tar_gz({f"{cudart_dir}/libcudart.so.12": b"so"}),
    }
    monkeypatch.setattr(box, "SKYDIVE_PREBUILT", {n: hashlib.sha256(b).hexdigest() for n, b in archives.items()})
    fetched: list[str] = []

    def urlopen(req, timeout=0):
        name = req.full_url.rsplit("/", 1)[1]
        fetched.append(req.full_url)
        return _Resp(archives[name] + (b"tampered" if corrupt else b""))

    runs: list[tuple[list[str], dict]] = []

    def run(args, **kw):
        runs.append((list(args), dict(kw.get("env") or {})))
        out = devices if "--list-devices" in args else "version: 13753"
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(box.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(box.subprocess, "run", run)
    monkeypatch.setattr(box, "llama_server_usable", lambda p: False)  # nothing built here before
    monkeypatch.setattr(box.subprocess, "Popen", lambda *a, **k: pytest.fail("must not build from source"))
    monkeypatch.setattr(box, "PREBUILT_RETRY_S", 0)
    return fetched, runs


def test_release_build_is_preferred_and_keeps_the_driver_path(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    os.makedirs(root)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/usr/local/nvidia/lib64")  # where Kaggle keeps libcuda.so.1
    fetched, runs = _release(monkeypatch, tmp_path)
    got = box.ensure_llama_server(None, root, T4_2X)
    lib, cudart = box.prebuilt_dirs(root)
    assert got == os.path.join(lib, "llama-server")
    assert all(u.startswith("https://github.com/ggml-org/llama.cpp/releases/download/") for u in fetched) and len(fetched) == 2
    env = runs[-1][1]
    assert runs[-1][0][1:] == ["--list-devices"]
    assert env["LD_LIBRARY_PATH"] == ":".join([lib, cudart, "/usr/local/nvidia/lib64"])  # prepended, never replaced
    assert int(env["CUDA_CACHE_MAXSIZE"]) >= 2**30 and env["CUDA_CACHE_PATH"].startswith(root)
    # A second boot reuses the verified archives: nothing is downloaded again.
    fetched.clear()
    assert box.ensure_llama_server(None, root, T4_2X) == got and fetched == []


def test_tampered_release_falls_back_to_building(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    os.makedirs(root)
    _release(monkeypatch, tmp_path, corrupt=True)
    assert box.prebuilt_llama(None, root) is None
    assert not [f for f in os.listdir(os.path.join(root, "prebuilt")) if f.endswith((".tar.gz", ".part"))]


def test_release_that_cannot_see_the_gpu_is_not_used(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    os.makedirs(root)
    _release(monkeypatch, tmp_path, devices="Available devices:\n  (none)\n")
    assert box.prebuilt_llama(None, root) is None
    assert box.llama_cuda_devices("x", {}) == 0


def test_release_slow_during_the_model_download_gets_a_second_look(monkeypatch, tmp_path):
    # 2026-12-28, a fresh Kaggle box: the check ran while 20 GB of weights were downloading and fell back to an
    # hour-long source build, yet the release saw both T4s a few minutes later.
    root = str(tmp_path / "skydive")
    os.makedirs(root)
    _release(monkeypatch, tmp_path)
    real_run = box.subprocess.run
    seen: list = []

    def slow_first(args, **kw):
        seen.append((list(args), kw.get("timeout")))
        if "--version" in args and sum(1 for a, _ in seen if "--version" in a) == 1:
            raise box.subprocess.TimeoutExpired(args, kw.get("timeout"))
        return real_run(args, **kw)

    monkeypatch.setattr(box.subprocess, "run", slow_first)
    lib, _cudart = box.prebuilt_dirs(root)
    assert box.prebuilt_llama(None, root) == os.path.join(lib, "llama-server")
    assert [t for a, t in seen if "--version" in a] == [box.PREBUILT_VERSION_TIMEOUT_S] * 2
    assert box.PREBUILT_VERSION_TIMEOUT_S >= 120 and box.LIST_DEVICES_TIMEOUT_S >= 120


def test_archive_escaping_its_folder_is_refused(monkeypatch, tmp_path):
    root = str(tmp_path / "skydive")
    os.makedirs(root)
    _release(monkeypatch, tmp_path, evil=True)
    assert box.prebuilt_llama(None, root) is None
    assert not (tmp_path / "skydive" / "escape.txt").exists()


def test_source_build_can_be_forced(monkeypatch, tmp_path):
    monkeypatch.setenv("SKYDIVE_LLAMA_BUILD", "source")
    monkeypatch.setattr(box, "prebuilt_llama", lambda *a: pytest.fail("the release must be skipped"))
    monkeypatch.setattr(box, "llama_server_usable", lambda p: True)
    root = str(tmp_path / "skydive")
    assert box.ensure_llama_server(None, root, T4_2X) == box.llama_server_bin(root)


def test_warmup_sends_an_image_and_a_tool(monkeypatch):
    seen = {}

    def urlopen(req, timeout=0):
        seen["url"], seen["body"], seen["timeout"] = req.full_url, json.loads(req.data), timeout
        return _Resp(b"{}")

    monkeypatch.setattr(box.urllib.request, "urlopen", urlopen)
    assert box.skydive_warmup(8090) is True
    body = seen["body"]
    assert seen["url"] == "http://127.0.0.1:8090/v1/chat/completions" and seen["timeout"] >= 120
    parts = body["messages"][0]["content"]
    img = next(p for p in parts if p["type"] == "image_url")["image_url"]["url"]
    import base64 as b64

    assert b64.b64decode(img.split(",", 1)[1])[:8] == b"\x89PNG\r\n\x1a\n"
    assert body["tools"][0]["function"]["name"] == "answer" and body["max_tokens"] <= 16
    monkeypatch.setattr(box.urllib.request, "urlopen", mock.Mock(side_effect=OSError("down")))
    assert box.skydive_warmup(8090) is False
