"""sabha/skydive/hands/__main__.py (manual sign-in) and chrome.py (reusing a leftover agent Chrome)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sabha.skydive.hands import __main__ as cli
from sabha.skydive.hands import chrome as chrome_mod
from sabha.skydive.hands.config import HandsConfig


@pytest.fixture()
def cfg(tmp_path: Path) -> HandsConfig:
    return HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=True)


@pytest.fixture()
def launched(monkeypatch):
    calls: list[list[str]] = []

    class FakePopen:
        def __init__(self, args, *a, **k):
            calls.append(list(args))

        def wait(self):
            return 0

    monkeypatch.setattr(cli, "find_chrome", lambda _p=None: Path("chrome.exe"))
    monkeypatch.setattr(cli.subprocess, "Popen", FakePopen)
    return calls


def test_login_opens_the_given_site_without_remote_debugging(cfg, launched, monkeypatch):
    monkeypatch.setattr(cli, "_console_request", lambda *a, **k: None)
    assert cli.cmd_login(cfg, "agent", "https://x.com") == 0
    args = launched[0]
    assert args[-1] == "https://x.com" and "--disable-gpu" in args
    assert f"--user-data-dir={cfg.agent_profile_dir}" in args
    assert not any(a.startswith("--remote-debugging") for a in args)


def test_login_refuses_while_the_daemon_runs(cfg, launched, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_console_request", lambda *a, **k: {"paired": True})
    assert cli.cmd_login(cfg, "agent", "https://x.com") == 1
    assert launched == [] and "hands daemon is running" in capsys.readouterr().err


def test_login_refuses_while_a_debugged_agent_chrome_is_open(cfg, launched, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_console_request", lambda *a, **k: None)
    monkeypatch.setattr(cli, "read_devtools_active_port", lambda _d: (9222, "/devtools/browser/x"))

    async def alive(*_a, **_k):
        return {"Browser": "Chrome/159"}

    monkeypatch.setattr(cli, "probe_devtools", alive)
    assert cli.cmd_login(cfg, "launcher") == 1
    assert launched == [] and "debugged agent Chrome" in capsys.readouterr().err


def test_login_rejects_a_url_that_is_not_http(cfg, launched):
    assert cli.cmd_login(cfg, "agent", "file:///C:/Windows") == 2
    assert launched == []


HEADLESS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "HeadlessChrome/159.0.0.0 Safari/537.36")
WINDOW_UA = HEADLESS_UA.replace("HeadlessChrome/", "Chrome/")


def _leftover(monkeypatch, tmp_path: Path, user_agent: str):
    """A DevToolsActivePort that answers like a Chrome of the given kind, until it is closed."""
    profile = tmp_path / "agent"
    profile.mkdir()
    (profile / chrome_mod.DEVTOOLS_PORT_FILE).write_text("9333\n/devtools/browser/old\n", encoding="utf-8")
    state = {"open": True, "closed": []}

    async def probe(port, ws_path, *, timeout=2.0):
        info = {"Browser": "Chrome/159.0.8154.113", "User-Agent": user_agent,  # what Chrome 159 really answers
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}{ws_path}"}
        return info if state["open"] else None

    async def close(ws_url, *, timeout=5.0):
        state["closed"].append(ws_url)
        state["open"] = False

    monkeypatch.setattr(chrome_mod, "probe_devtools", probe)
    monkeypatch.setattr(chrome_mod, "close_devtools_browser", close)
    monkeypatch.setattr(chrome_mod, "find_chrome", lambda _p=None: None)  # a fresh launch stops here
    return profile, state


def test_a_leftover_headless_chrome_is_not_reused_for_a_window(monkeypatch, tmp_path: Path):
    profile, state = _leftover(monkeypatch, tmp_path, HEADLESS_UA)
    proc = chrome_mod.ChromeProcess(profile_dir=profile, mode="window")
    with pytest.raises(FileNotFoundError):  # it went on to launch a window instead of reusing
        asyncio.run(proc.start(timeout=5.0))
    assert state["closed"] == ["ws://127.0.0.1:9333/devtools/browser/old"]


def test_a_leftover_chrome_of_the_right_mode_is_reused(monkeypatch, tmp_path: Path):
    profile, state = _leftover(monkeypatch, tmp_path, HEADLESS_UA)
    proc = chrome_mod.ChromeProcess(profile_dir=profile, mode="headless")
    assert asyncio.run(proc.start(timeout=5.0)) == "ws://127.0.0.1:9333/devtools/browser/old"
    assert proc.reused and state["closed"] == []
    assert chrome_mod.is_headless({"Browser": "Chrome/159", "User-Agent": HEADLESS_UA})
    assert not chrome_mod.is_headless({"Browser": "Chrome/159", "User-Agent": WINDOW_UA})


def test_a_leftover_window_is_not_reused_for_headless(monkeypatch, tmp_path: Path):
    profile, state = _leftover(monkeypatch, tmp_path, WINDOW_UA)
    with pytest.raises(FileNotFoundError):
        asyncio.run(chrome_mod.ChromeProcess(profile_dir=profile, mode="headless").start(timeout=5.0))
    assert len(state["closed"]) == 1
