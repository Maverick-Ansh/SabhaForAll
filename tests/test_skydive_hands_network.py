"""Real headless Chrome tests for the CDP Fetch network guard & browser hardening.

Verifies:
- Default mode is `"headless"` and Chrome flags include `--deny-permission-prompts` & `--disable-gpu`.
- Navigating, HTTP 302 redirecting, or opening popups (`target=_blank` & `window.open`) to
  127.0.0.1 (non-allowed port), [::1], 192.168.1.1, 10.0.0.1, localhost, or http://user:pw@host
  is refused BEFORE any bytes hit the forbidden target.
- An explicitly allowed fixture origin passed per-instance (`allow_origins={base_url}`) works.
- File chooser dialogs are intercepted (`Page.setInterceptFileChooserDialog`) and never open/hang.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import web
import pytest

from sabha.skydive.hands.browser import AgentBrowser
from sabha.skydive.hands.chrome import build_chrome_args, find_chrome

CHROME_EXE = find_chrome()
requires_chrome = pytest.mark.skipif(CHROME_EXE is None, reason="Google Chrome not installed")


def test_default_headless_and_deny_permission_flag(tmp_path: Path):
    args = build_chrome_args(Path("/bin/chrome"), tmp_path / "p")
    assert "--headless=new" in args
    assert "--disable-gpu" in args
    assert "--deny-permission-prompts" in args

    b = AgentBrowser(profile_dir=tmp_path / "agent")
    assert b.mode == "headless"


@requires_chrome
def test_network_guard_direct_redirect_popup_and_file_chooser(tmp_path: Path):
    async def run() -> None:
        blocked_hits: list[str] = []

        # Server B: forbidden local server (NOT in allow_origins). Must receive ZERO HTTP hits!
        blocked_app = web.Application()

        async def blocked_handler(request: web.Request) -> web.Response:
            blocked_hits.append(request.path_qs)
            return web.Response(text="SECRET_LOCAL_SERVICE", content_type="text/html")

        blocked_app.router.add_route("*", "/{tail:.*}", blocked_handler)
        blocked_runner = web.AppRunner(blocked_app)
        await blocked_runner.setup()
        blocked_site = web.TCPSite(blocked_runner, "127.0.0.1", 0)
        await blocked_site.start()
        blocked_port = blocked_site._server.sockets[0].getsockname()[1]
        blocked_url = f"http://127.0.0.1:{blocked_port}/secret"
        blocked_localhost_url = f"http://localhost:{blocked_port}/secret"

        # Server A: allowed fixture server (explicitly passed to AgentBrowser via allow_origins).
        allowed_app = web.Application()

        async def index_handler(_request: web.Request) -> web.Response:
            html = f"""<!DOCTYPE html>
            <html><head><title>Allowed Fixture</title></head>
            <body>
              <h1>Fixture OK</h1>
              <a id="popup-ip" href="{blocked_url}" target="_blank">Popup Blocked IP</a>
              <button id="winopen-btn" type="button" onclick="window.open('{blocked_localhost_url}', '_blank')">WinOpen Localhost</button>
              <input id="file-input" type="file" />
            </body></html>"""
            return web.Response(text=html, content_type="text/html")

        async def redir_ip(_request: web.Request) -> web.Response:
            raise web.HTTPFound(location=blocked_url)

        async def redir_localhost(_request: web.Request) -> web.Response:
            raise web.HTTPFound(location=blocked_localhost_url)

        allowed_app.router.add_get("/", index_handler)
        allowed_app.router.add_get("/redir-ip", redir_ip)
        allowed_app.router.add_get("/redir-localhost", redir_localhost)

        allowed_runner = web.AppRunner(allowed_app)
        await allowed_runner.setup()
        allowed_site = web.TCPSite(allowed_runner, "127.0.0.1", 0)
        await allowed_site.start()
        allowed_port = allowed_site._server.sockets[0].getsockname()[1]
        allowed_origin = f"http://127.0.0.1:{allowed_port}"

        browser = AgentBrowser(
            chrome_path=CHROME_EXE,
            profile_dir=tmp_path / "net-guard-prof",
            mode="headless",
            allow_origins={allowed_origin},
            settle_quiet_s=0.05,
            settle_cap_s=0.5,
        )
        try:
            await browser.start()

            # 1. Allowed fixture page succeeds.
            nav_ok = await browser.act({"kind": "navigate", "url": f"{allowed_origin}/"})
            assert nav_ok["status"] == "done", nav_ok
            obs = await browser.observe(shot=False)
            assert obs["title"] == "Allowed Fixture"

            # 2. Direct navigations to forbidden destinations are refused.
            for forbidden in (
                blocked_url,
                blocked_localhost_url,
                "http://[::1]:8080/",
                "http://192.168.1.1/",
                "http://10.0.0.1/",
                "http://localhost:47900/",
                "http://user:pw@example.com/",
            ):
                res = await browser.act({"kind": "navigate", "url": forbidden})
                assert res["status"] == "failed", f"should refuse navigate to {forbidden}: {res}"

            # 3. HTTP 302 redirect from allowed origin -> blocked 127.0.0.1 port is intercepted by Fetch.
            browser.clear_blocked_requests()
            res_r1 = await browser.act({"kind": "navigate", "url": f"{allowed_origin}/redir-ip"})
            assert res_r1["status"] == "failed", res_r1
            assert any(blocked_url in u for u, _ in browser.blocked_requests), browser.blocked_requests

            # 4. HTTP 302 redirect from allowed origin -> localhost is intercepted by Fetch.
            browser.clear_blocked_requests()
            res_r2 = await browser.act({"kind": "navigate", "url": f"{allowed_origin}/redir-localhost"})
            assert res_r2["status"] == "failed", res_r2
            assert any("localhost" in u for u, _ in browser.blocked_requests), browser.blocked_requests

            # 5. Popup via <a target="_blank"> to blocked IP is intercepted BEFORE its first request.
            nav_back = await browser.act({"kind": "navigate", "url": f"{allowed_origin}/"})
            assert nav_back["status"] == "done"
            obs2 = await browser.observe(shot=False)
            popup_link = next(e for e in obs2["elements"] if e["name"] == "Popup Blocked IP")
            browser.clear_blocked_requests()
            await browser.act({"kind": "click", "id": popup_link["id"]})
            await asyncio.sleep(0.4)
            assert any(blocked_url in u for u, _ in browser.blocked_requests), browser.blocked_requests

            # 6. Popup via window.open() to localhost is intercepted BEFORE its first request.
            await browser.act({"kind": "switch_tab", "tab": "T1"})
            obs3 = await browser.observe(shot=False)
            winopen_btn = next(e for e in obs3["elements"] if e["name"] == "WinOpen Localhost")
            browser.clear_blocked_requests()
            await browser.act({"kind": "click", "id": winopen_btn["id"]})
            await asyncio.sleep(0.4)
            assert any("localhost" in u for u, _ in browser.blocked_requests), browser.blocked_requests

            # 7. Clicking <input type="file"> never hangs / opens OS file picker.
            await browser.act({"kind": "switch_tab", "tab": "T1"})
            obs4 = await browser.observe(shot=False)
            file_inp = next(e for e in obs4["elements"] if e["tag"] == "input" and e["type"] == "file")
            res_file = await asyncio.wait_for(
                browser.act({"kind": "click", "id": file_inp["id"]}),
                timeout=5.0,
            )
            assert res_file["status"] == "done"

            # Crucial invariant: ZERO HTTP requests ever reached the forbidden server!
            assert blocked_hits == [], f"forbidden server received requests: {blocked_hits}"
        finally:
            await browser.close()
            await allowed_runner.cleanup()
            await blocked_runner.cleanup()

    asyncio.run(run())
