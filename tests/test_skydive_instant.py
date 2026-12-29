"""Tests for Skydive hands-side instant command grammar and local execution."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from sabha.skydive.hands import instant
from sabha.skydive.hands.config import HandsConfig, HandsState
from sabha.skydive.hands.daemon import HandsDaemon
from sabha.skydive.hands.policy import Policy
from tests.test_skydive_hands_link import KEY as LINK_KEY, FakeBrowser, FakeHub


# ------------------------------------------------------------------ grammar unit tests


def test_instant_scroll_and_repeat():
    m = instant.match("scroll down")
    assert m is not None and m.action == {"kind": "scroll", "direction": "down", "amount": 0.8}
    assert m.scroll == ("down", 0.8)

    m_up = instant.match("Scroll up a bit.")
    assert m_up is not None and m_up.action == {"kind": "scroll", "direction": "up", "amount": 0.35}

    m_half = instant.match("scroll down half a page")
    assert m_half is not None and m_half.action == {"kind": "scroll", "direction": "down", "amount": 0.5}

    m_pages = instant.match("scroll down 2 pages")
    assert m_pages is not None and m_pages.action == {"kind": "scroll", "direction": "down", "amount": 2.0}

    m_num = instant.match("scroll up 1.5")
    assert m_num is not None and m_num.action == {"kind": "scroll", "direction": "up", "amount": 1.5}

    m_px = instant.match("scroll down 400px")
    assert m_px is not None and m_px.action == {"kind": "scroll", "dx": 0, "dy": 400}

    m_pg = instant.match("page down")
    assert m_pg is not None and m_pg.action == {"kind": "scroll", "direction": "down", "amount": 0.9}

    # "again" / "a little more" require a recent scroll within the repeat window.
    assert instant.match("again", last_scroll=None, now=100.0) is None
    assert instant.match("a little more", last_scroll=None, now=100.0) is None
    assert instant.match("again", last_scroll=(80.0, "down", 0.8), now=100.0) is None  # expired (>15s)

    rep = instant.match("again", last_scroll=(95.0, "down", 0.8), now=100.0)
    assert rep is not None and rep.action == {"kind": "scroll", "direction": "down", "amount": 0.8}

    little = instant.match("a little more", last_scroll=(95.0, "up", 1.0), now=100.0)
    assert little is not None and little.action == {"kind": "scroll", "direction": "up", "amount": 0.5}


def test_instant_navigation_and_tabs():
    assert instant.match("back").action == {"kind": "back"}
    assert instant.match("go back").action == {"kind": "back"}
    assert instant.match("forward").action == {"kind": "forward"}
    assert instant.match("reload").action == {"kind": "reload"}
    assert instant.match("refresh").action == {"kind": "reload"}

    assert instant.match("new tab").action == {"kind": "new_tab", "url": "about:blank"}
    assert instant.match("open a new tab").action == {"kind": "new_tab", "url": "about:blank"}
    assert instant.match("close tab").action == {"kind": "close_tab"}
    assert instant.match("close this tab").action == {"kind": "close_tab"}

    nxt = instant.match("next tab")
    assert nxt is not None and nxt.kind == "next_tab" and nxt.action is None
    prv = instant.match("previous tab")
    assert prv is not None and prv.kind == "prev_tab" and prv.action is None
    prv2 = instant.match("prev tab")
    assert prv2 is not None and prv2.kind == "prev_tab"


def test_instant_open_domain_or_url():
    assert instant.match("open example.com").action == {"kind": "navigate", "url": "https://example.com"}
    assert instant.match("open https://news.ycombinator.com/newest.").action == {
        "kind": "navigate",
        "url": "https://news.ycombinator.com/newest",
    }
    assert instant.match("go to docs.python.org/3/").action == {
        "kind": "navigate",
        "url": "https://docs.python.org/3/",
    }
    # Localhost / private IP / dangerous schemes still match so policy.py decides (never silently bypassed).
    assert instant.match("open http://127.0.0.1:47900").action == {
        "kind": "navigate",
        "url": "http://127.0.0.1:47900",
    }
    assert instant.match("open file:///etc/passwd").action == {
        "kind": "navigate",
        "url": "file:///etc/passwd",
    }
    # Non-domains and filenames must NOT match (fall through to model).
    for non_url in (
        "open settings",
        "open the login page",
        "open report.pdf",
        "open notes.txt",
        "open photo.png",
        "open example.com and search for flights",
    ):
        assert instant.match(non_url) is None, f"should not match: {non_url}"


def test_instant_zoom_and_press():
    assert instant.match("zoom in", platform="win32").action == {"kind": "press", "keys": "Control+="}
    assert instant.match("zoom out", platform="linux").action == {"kind": "press", "keys": "Control+-"}
    assert instant.match("zoom reset", platform="win32").action == {"kind": "press", "keys": "Control+0"}
    assert instant.match("reset zoom", platform="darwin").action == {"kind": "press", "keys": "Meta+0"}
    assert instant.match("zoom in", platform="darwin").action == {"kind": "press", "keys": "Meta+="}
    assert instant.match("zoom out", platform="darwin").action == {"kind": "press", "keys": "Meta+-"}

    assert instant.match("press enter").action == {"kind": "press", "keys": "Enter"}
    assert instant.match("press esc").action == {"kind": "press", "keys": "Escape"}
    assert instant.match("press ctrl+l").action == {"kind": "press", "keys": "Control+l"}
    assert instant.match("press alt+left").action == {"kind": "press", "keys": "Alt+ArrowLeft"}
    assert instant.match("press shift+tab").action == {"kind": "press", "keys": "Shift+Tab"}
    assert instant.match("press cmd+shift+r").action == {"kind": "press", "keys": "Meta+Shift+r"}

    # Invalid keys / natural-language instructions fall through to model.
    for bad in ("press Send", "press the submit button", "press", "press Control+"):
        assert instant.match(bad) is None, f"should not match: {bad}"


def test_instant_skips_click_type_and_complex_tasks():
    for text in (
        "",
        "click Search",
        "click the first result",
        "type hello world",
        "scroll down and click next",
        "open github.com then check notifications",
        "find the cheapest flight to Delhi",
    ):
        assert instant.match(text) is None, f"should not match: {text}"


# ------------------------------------------------------------------ daemon integration tests


def _make_local_daemon(tmp_path: Path, browser: FakeBrowser, *, hub_origin: str = "") -> HandsDaemon:
    cfg = HandsConfig.load(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", create=True)
    cfg.hub_url = hub_origin
    cfg.pair_key_b64 = "a" * 44
    cfg.min_action_gap_s = 0.0
    cfg.save()
    state = HandsState.load(cfg.state_path)
    return HandsDaemon(
        cfg,
        state=state,
        policy=Policy(),
        browser=browser,  # type: ignore[arg-type]
        approval_timeout_s=5.0,
    )


def test_instant_runs_locally_without_hub_logs_clocks_and_repeats_scroll(tmp_path: Path):
    async def run() -> None:
        browser = FakeBrowser()
        daemon = _make_local_daemon(tmp_path, browser)
        try:
            # No hub connected (daemon.link is None): instant command still runs locally!
            sub = daemon.submit_user_task("scroll down")
            assert sub["instant"] is True
            assert daemon._last_instant_task is not None
            res = await daemon._last_instant_task
            assert res["status"] == "done"
            assert browser.act_calls == [{"kind": "scroll", "direction": "down", "amount": 0.8}]
            assert set(res["clocks"].keys()) == {
                "gap_ms", "check_ms", "approval_ms", "run_ms", "settle_ms", "observe_ms", "total_ms"
            }

            # "again" repeats the scroll; "a little more" repeats at half amplitude.
            res2 = await daemon.run_instant("again")
            assert res2 is not None and res2["status"] == "done"
            assert browser.act_calls[-1] == {"kind": "scroll", "direction": "down", "amount": 0.8}

            res3 = await daemon.run_instant("a little more")
            assert res3 is not None and res3["status"] == "done"
            assert browser.act_calls[-1] == {"kind": "scroll", "direction": "down", "amount": 0.4}

            # Verify actions.jsonl logged clocks + source == "instant".
            lines = [json.loads(l) for l in daemon.config.actions_log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            inst_logs = [e for e in lines if e.get("source") == "instant"]
            assert len(inst_logs) == 3
            assert all("clocks" in e for e in inst_logs)

            # Non-matching command still requires hub.
            with pytest.raises(RuntimeError, match="not connected to hub"):
                daemon.submit_user_task("click Search")
        finally:
            await daemon.stop_daemon()

    asyncio.run(run())


def test_instant_passes_policy_approval_stop_and_tab_cycling(tmp_path: Path):
    async def run() -> None:
        browser = FakeBrowser()
        daemon = _make_local_daemon(tmp_path, browser)
        try:
            # 1. Blocked by policy.py (loopback navigation): browser.act must NOT run.
            res_blk = await daemon.run_instant("open http://127.0.0.1:47900")
            assert res_blk is not None and res_blk["status"] == "blocked"
            assert browser.act_calls == []

            # 2. Sensitive domain triggers local approval -> approve executes, deny refuses.
            sub_ok = daemon.submit_user_task("open https://paypal.com")
            assert sub_ok["instant"] is True
            # Wait for pending approval to appear.
            for _ in range(50):
                if daemon._pending_approvals:
                    break
                await asyncio.sleep(0.01)
            assert len(daemon._pending_approvals) == 1
            ap_id = next(iter(daemon._pending_approvals))
            assert daemon.decide_approval(ap_id, "approve")
            res_ok = await daemon._last_instant_task
            assert res_ok["status"] == "done"
            assert browser.act_calls[-1] == {"kind": "navigate", "url": "https://paypal.com"}

            # Use a fresh sensitive domain for the deny check (paypal.com was already approved in this session).
            sub_no = daemon.submit_user_task("open https://chase.com")
            assert sub_no["instant"] is True
            for _ in range(50):
                if daemon._pending_approvals:
                    break
                await asyncio.sleep(0.01)
            ap_id2 = next(iter(daemon._pending_approvals))
            assert daemon.decide_approval(ap_id2, "deny")
            res_no = await daemon._last_instant_task
            assert res_no["status"] == "denied"
            assert len(browser.act_calls) == 1

            # 3. Tab cycling (next tab / previous tab).
            async def _fake_tabs() -> list[dict[str, Any]]:
                return [
                    {"id": "T1", "url": "https://a.example", "title": "A", "active": False},
                    {"id": "T2", "url": "https://b.example", "title": "B", "active": True},
                    {"id": "T3", "url": "https://c.example", "title": "C", "active": False},
                ]

            browser.tabs = _fake_tabs  # type: ignore[method-assign]
            r_next = await daemon.run_instant("next tab")
            assert r_next is not None and r_next["status"] == "done"
            assert browser.act_calls[-1] == {"kind": "switch_tab", "tab": "T3"}

            r_prev = await daemon.run_instant("previous tab")
            assert r_prev is not None and r_prev["status"] == "done"
            assert browser.act_calls[-1] == {"kind": "switch_tab", "tab": "T1"}

            # 4. STOP blocks instant commands.
            await daemon.trigger_stop(notify_hub=False)
            n_before = len(browser.act_calls)
            r_stp = await daemon.run_instant("scroll down")
            assert r_stp is not None and r_stp["status"] == "stopped"
            assert len(browser.act_calls) == n_before
        finally:
            await daemon.stop_daemon()

    asyncio.run(run())


def test_instant_goes_to_hub_when_task_is_running(tmp_path: Path):
    """When a hub task is already running, console input matching the instant grammar must go to the hub."""
    async def run() -> None:
        hub = FakeHub(LINK_KEY)
        await hub.start()
        browser = FakeBrowser()
        from tests.test_skydive_hands_link import _make_daemon

        daemon = _make_daemon(tmp_path, hub.origin, browser=browser, min_action_gap_s=0.0)
        daemon.config.accept_ui_tasks = True
        try:
            await daemon.start()
            await asyncio.wait_for(hub.connected_event.wait(), timeout=5.0)
            await hub.recv_until(lambda f: f.get("t") == "status")

            # Start a task so hands has an active grant.
            await hub.send({"t": "task.start", "id": "r1", "task": {"id": "t_busy", "text": "do work", "origin": "ui"}})
            grant = await hub.recv_until(lambda f: f.get("t") == "task.grant" and f.get("re") == "r1")
            assert grant["granted"] is True

            # Submitting "scroll down" while a task is running must NOT run locally; it forwards to hub.
            res = daemon.submit_user_task("scroll down")
            assert "instant" not in res
            assert "client_id" in res
            sent = await hub.recv_until(lambda f: f.get("t") == "user.task")
            assert sent["text"] == "scroll down"
            assert browser.act_calls == []
        finally:
            await daemon.stop_daemon()
            await hub.close()

    asyncio.run(run())
