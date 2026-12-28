"""Tests for hands/console.py security invariants, happy paths, SSE, and CLI/DPAPI."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from sabha.skydive import protocol
from sabha.skydive.hands import __main__ as cli
from sabha.skydive.hands.config import DPAPI_PREFIX, HandsConfig, HandsState, protect_secret, unprotect_secret
from sabha.skydive.hands.console import TOKEN_HEADER, ConsoleServer
from sabha.skydive.hands.daemon import HandsDaemon


class _MinimalBrowser:
    is_running = True
    chrome_version = "159.0"
    active_tab = "T1"
    _tabs = {"T1": True}

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass


def test_console_security_and_happy_paths(tmp_path: Path):
    async def run() -> None:
        cfg = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=True)
        daemon = HandsDaemon(cfg, browser=_MinimalBrowser(), use_watcher=False)
        daemon._last_screenshot = b"\xff\xd8\xff\xd9"  # minimal JPEG sentinel
        server = ConsoleServer(daemon, port=0, token=cfg.console_token)
        await server.start()
        base = f"http://127.0.0.1:{server.port}"
        good_headers = {TOKEN_HEADER: server.token}
        try:
            async with aiohttp.ClientSession() as http:
                # 1. Bad Host header -> 403 (DNS rebinding protection)
                for bad_host in ("evil.com", f"127.0.0.1.evil.com:{server.port}", "127.0.0.1:9999"):
                    async with http.get(f"{base}/api/state", headers={**good_headers, "Host": bad_host}) as r:
                        assert r.status == 403, f"bad Host {bad_host} must be 403, got {r.status}"

                # 2. Missing or bad X-Skydive-Console token -> 401 on all /api routes
                for route in ("/api/state", "/api/events", "/api/live.jpg"):
                    async with http.get(f"{base}{route}") as r:
                        assert r.status == 401
                    async with http.get(f"{base}{route}", headers={TOKEN_HEADER: "wrong-token"}) as r:
                        assert r.status == 401
                async with http.post(f"{base}/api/stop", json={}) as r:
                    assert r.status == 401

                # 3. Foreign Origin header -> 403 (anti-CSRF)
                for bad_origin in ("http://evil.com", f"https://127.0.0.1:{server.port}", "null"):
                    async with http.post(
                        f"{base}/api/stop",
                        headers={**good_headers, "Origin": bad_origin},
                        json={},
                    ) as r:
                        assert r.status == 403, f"foreign Origin {bad_origin} must be 403"

                # 4. Static assets & strict security headers (no CORS, no-store, XFO DENY, CSP default-src 'self')
                async with http.get(f"{base}/") as r:
                    assert r.status == 200
                    html = await r.text()
                    assert "<script src=\"/console.js\"" in html
                    assert "<style>" not in html
                    assert "Access-Control-Allow-Origin" not in r.headers
                    assert r.headers.get("Cache-Control") == "no-store"
                    assert r.headers.get("X-Frame-Options") == "DENY"
                    assert "default-src 'self'" in (r.headers.get("Content-Security-Policy") or "")

                async with http.get(f"{base}/console.js") as r:
                    assert r.status == 200
                    js = await r.text()
                    assert "innerHTML" not in js
                    assert "textContent" in js

                # 5. Happy path: GET /api/state shows watcher/link/box/model separately
                async with http.get(f"{base}/api/state", headers={**good_headers, "Origin": base}) as r:
                    assert r.status == 200
                    st = await r.json()
                    conn = st["connection"]
                    assert {"watcher", "link", "box", "model"} <= set(conn.keys())
                    assert st["stopped"] is False
                    assert st["accept_ui_tasks"] is False
                    assert "downloads" in st and isinstance(st["downloads"], list)
                    assert "downloads_dir" in st and st["downloads_dir"]

                # 6. Happy path: live screenshot with token
                async with http.get(f"{base}/api/live.jpg", headers=good_headers) as r:
                    assert r.status == 200
                    assert await r.read() == b"\xff\xd8\xff\xd9"

                # 7. Happy path: settings update, STOP, Resume
                async with http.post(
                    f"{base}/api/settings",
                    headers={**good_headers, "Origin": base},
                    json={"accept_ui_tasks": True, "kaggle_notebook_url": "https://www.kaggle.com/code/u/nb/edit"},
                ) as r:
                    assert r.status == 200
                    data = await r.json()
                    assert data["settings"]["accept_ui_tasks"] is True

                async with http.post(f"{base}/api/stop", headers={**good_headers, "Origin": base}, json={}) as r:
                    assert r.status == 200
                    assert daemon.state.stopped is True

                async with http.post(f"{base}/api/resume", headers={**good_headers, "Origin": base}, json={}) as r:
                    assert r.status == 200
                    assert daemon.state.stopped is False

                # 8. Happy path: SSE /api/events with token header streams initial state & live updates
                async with http.get(f"{base}/api/events", headers=good_headers) as r:
                    assert r.status == 200
                    assert "text/event-stream" in (r.headers.get("Content-Type") or "")
                    first_lines = []
                    for _ in range(3):
                        line = (await asyncio.wait_for(r.content.readline(), timeout=2.0)).decode("utf-8")
                        first_lines.append(line)
                    joined = "".join(first_lines)
                    assert "event: state" in joined and "data:" in joined
        finally:
            await server.stop()
            await daemon.stop_daemon()

    asyncio.run(run())


def test_cli_pair_dpapi_stop_resume_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    cdir = tmp_path / "cfg"
    ddir = tmp_path / "data"

    # DPAPI round-trip directly
    sample = protocol.new_key()
    sealed = protect_secret(sample)
    if sys.platform == "win32":
        assert sealed.startswith(DPAPI_PREFIX)
        assert sample not in sealed
    assert unprotect_secret(sealed) == sample

    # CLI pair prints key ONCE with Kaggle instruction and stores it protected
    rc = cli.main(["--config-dir", str(cdir), "--data-dir", str(ddir), "pair"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "SKYDIVE_KEY=" in out
    assert "add it as a Kaggle Secret named SKYDIVE_KEY and attach it to your Sabha notebook" in out
    raw_cfg = json.loads((cdir / "config.json").read_text(encoding="utf-8"))
    if sys.platform == "win32":
        assert raw_cfg["key"].startswith(DPAPI_PREFIX)
    loaded = HandsConfig.load(config_dir=cdir, data_dir=ddir, create=False)
    assert loaded.paired and loaded.get_key_bytes() is not None

    # CLI stop -> latches state.json; resume -> clears state.json; status -> succeeds
    assert cli.main(["--config-dir", str(cdir), "--data-dir", str(ddir), "stop"]) == 0
    assert HandsState.load(cdir / "state.json").stopped is True
    assert cli.main(["--config-dir", str(cdir), "--data-dir", str(ddir), "status"]) == 0
    assert "LATCHED" in capsys.readouterr().out
    assert cli.main(["--config-dir", str(cdir), "--data-dir", str(ddir), "resume"]) == 0
    assert HandsState.load(cdir / "state.json").stopped is False
