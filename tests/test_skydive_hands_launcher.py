"""Real headless Chrome tests for hands/launcher.py against local Kaggle HTML fixtures.

Covers:
- Separate launcher Chrome profile enforcement (refuses sharing agent_profile_dir)
- Signed out -> `needs_login` + failure screenshot + login launcher hint
- Wrong accelerator + internet off + idle session -> opens Session options, sets GPU T4 x2 & Internet on,
  starts session, clicks Run All EXACTLY ONCE (never Save & Run All), waits for NEW boot id
- Internet off -> toggles switch on, presses Run All once, succeeds
- Quota exceeded -> `quota_exceeded` + failure screenshot
- Phone verification -> `needs_phone_verification` + failure screenshot
- Unknown UI -> `unknown_ui` + failure screenshot
- STOP aborts mid-wait cleanly
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiohttp import web
import pytest

from sabha.skydive.hands.chrome import find_chrome
from sabha.skydive.hands.launcher import KaggleLauncher

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "skydive_hands"
CHROME_EXE = find_chrome()
requires_chrome = pytest.mark.skipif(CHROME_EXE is None, reason="Google Chrome not installed")


def test_launcher_refuses_shared_agent_profile(tmp_path: Path):
    same = tmp_path / "shared-prof"
    async def dummy_wait(_old: str, _t: float, _ev: asyncio.Event) -> dict[str, Any] | None:
        return None

    with pytest.raises(ValueError, match="separate"):
        KaggleLauncher(
            profile_dir=same,
            agent_profile_dir=same,
            notebook_url_provider=lambda: "https://www.kaggle.com/code/u/nb/edit",
            wait_boot_fn=dummy_wait,
        )


@requires_chrome
def test_launcher_fixture_state_machine(tmp_path: Path):
    async def run() -> None:
        signals: list[dict[str, str]] = []

        app = web.Application()

        async def signal_handler(request: web.Request) -> web.Response:
            signals.append(dict(request.query))
            return web.Response(text="ok")

        app.router.add_get("/_launcher_signal", signal_handler)
        app.router.add_static("/", FIXTURES_DIR, show_index=False)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        origin = f"http://127.0.0.1:{port}"

        agent_prof = tmp_path / "chrome-agent"
        launcher_prof = tmp_path / "chrome-launcher"

        async def immediate_new_boot(old_boot: str, _timeout: float, _stop: asyncio.Event) -> dict[str, Any]:
            assert old_boot == "boot-old"
            return {"url": "https://new-box.trycloudflare.com", "box": "boot-new", "ts": 1735400000.0}

        def make_launcher(page: str, wait_fn=immediate_new_boot, step_timeout: float = 5.0) -> KaggleLauncher:
            return KaggleLauncher(
                profile_dir=launcher_prof,
                agent_profile_dir=agent_prof,
                notebook_url_provider=lambda: f"{origin}/{page}",
                wait_boot_fn=wait_fn,
                current_boot_provider=lambda: "boot-old",
                chrome_path=CHROME_EXE,
                mode="headless",
                allow_origins={origin},
                step_timeout_s=step_timeout,
                session_start_timeout_s=5.0,
                wait_boot_timeout_s=5.0,
            )

        try:
            # 1. Signed out
            l_out = make_launcher("kaggle_signed_out.html")
            st = await l_out.launch()
            assert st["state"] == "needs_login", st
            assert "login launcher" in st["error"]
            assert st["has_screenshot"] is True and l_out.last_screenshot is not None
            assert st["run_all_pressed"] is False

            # 2. Quota exceeded
            l_quota = make_launcher("kaggle_quota.html")
            st = await l_quota.launch()
            assert st["state"] == "quota_exceeded", st
            assert st["has_screenshot"] is True
            assert st["run_all_pressed"] is False

            # 3. Phone verification
            l_phone = make_launcher("kaggle_phone.html")
            st = await l_phone.launch()
            assert st["state"] == "needs_phone_verification", st
            assert st["has_screenshot"] is True

            # 4. Unknown UI (short step_timeout so test stays fast)
            l_unk = make_launcher("kaggle_unknown_ui.html", step_timeout=1.2)
            st = await l_unk.launch()
            assert st["state"] == "unknown_ui", st
            assert st["has_screenshot"] is True

            # 5. Wrong accelerator + internet off + idle session -> fixes both, starts session, clicks Run All once!
            signals.clear()
            l_fix = make_launcher("kaggle_wrong_accel.html")
            st = await l_fix.launch()
            assert st["state"] == "ready", st
            assert st["new_boot"] == "boot-new"
            assert st["run_all_pressed"] is True
            assert len(signals) == 1
            assert signals[0] == {"event": "run_all", "accel": "t4x2", "net": "true"}

            # 6. Internet off (role="switch") -> toggles on, presses Run All once!
            signals.clear()
            l_net = make_launcher("kaggle_internet_off.html")
            st = await l_net.launch()
            assert st["state"] == "ready", st
            assert len(signals) == 1
            assert signals[0] == {"event": "run_all", "net": "true"}

            # 7. Already-configured success page -> Run All pressed once, Save & Run All NEVER pressed!
            signals.clear()
            l_ok = make_launcher("kaggle_success.html")
            st = await l_ok.launch()
            assert st["state"] == "ready", st
            assert signals == [{"event": "run_all", "accel": "t4x2", "net": "true"}]

            # 8. STOP aborts mid-wait!
            waiting_started = asyncio.Event()

            async def slow_wait(_old: str, _timeout: float, stop_ev: asyncio.Event) -> dict[str, Any] | None:
                waiting_started.set()
                await stop_ev.wait()
                return None

            l_stop = make_launcher("kaggle_success.html", wait_fn=slow_wait)
            task = asyncio.create_task(l_stop.launch())
            await asyncio.wait_for(waiting_started.wait(), timeout=10.0)
            await l_stop.abort()
            st_stop = await task
            assert st_stop["state"] == "stopped", st_stop
        finally:
            await runner.cleanup()

    asyncio.run(run())
