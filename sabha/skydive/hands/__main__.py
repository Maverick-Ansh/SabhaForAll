"""CLI entrypoint for Sabha Skydive laptop hands (docs/SKYDIVE.md section 6).

Usage:
    python -m sabha.skydive.hands run [--mode headless|window] [--no-open] [--port PORT]
    python -m sabha.skydive.hands pair
    python -m sabha.skydive.hands login agent|launcher
    python -m sabha.skydive.hands stop
    python -m sabha.skydive.hands resume
    python -m sabha.skydive.hands status
    python -m sabha.skydive.hands open
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from sabha.skydive import protocol
from sabha.skydive.hands.chrome import find_chrome, probe_devtools, read_devtools_active_port
from sabha.skydive.hands.config import HandsConfig, HandsState
from sabha.skydive.hands.console import TOKEN_HEADER, ConsoleServer
from sabha.skydive.hands.daemon import HandsDaemon
from sabha.skydive.hands.launcher import KaggleLauncher

log = logging.getLogger("sabha.skydive.hands")


def _console_request(
    cfg: HandsConfig,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 3.0,
) -> dict[str, Any] | None:
    """Talk to a running local console server on 127.0.0.1:<port>, or return None if unreachable."""
    url = f"http://127.0.0.1:{cfg.console_port}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        TOKEN_HEADER: cfg.console_token,
        "Host": f"127.0.0.1:{cfg.console_port}",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def cmd_pair(cfg: HandsConfig) -> int:
    """Generate a new 64-hex SKYDIVE_KEY, store DPAPI-protected (Win) / 0600 (POSIX), print ONCE."""
    key_hex = protocol.new_key()
    cfg.set_key_hex(key_hex)
    cfg.save()
    topic = protocol.topic(protocol.parse_key(key_hex))
    print(f"SKYDIVE_KEY={key_hex}")
    print("add it as a Kaggle Secret named SKYDIVE_KEY and attach it to your Sabha notebook")
    print(f"(ntfy topic: {topic}; key saved to {cfg.config_path})")
    return 0


def _profile_in_use(cfg: HandsConfig, profile_dir: Path) -> str:
    """Why manual sign-in must not start now, or "" if it may.

    A second Chrome on a profile that is already open hands its window to the running instance. If that instance
    is the daemon's (debugged) Chrome, you would be typing your password into a browser under automation.
    """
    if _console_request(cfg, "GET", "/api/state", timeout=1.5) is not None:
        return "the hands daemon is running"
    port_info = read_devtools_active_port(profile_dir)
    if port_info is not None and asyncio.run(probe_devtools(*port_info, timeout=1.5)) is not None:
        return "a debugged agent Chrome is still running on this profile"
    return ""


def cmd_login(cfg: HandsConfig, target: str, url: str | None = None) -> int:
    """Open agent or launcher Chrome visibly WITHOUT remote debugging for manual sign-in."""
    if target not in ("agent", "launcher"):
        print(f"Error: login target must be 'agent' or 'launcher', got {target!r}", file=sys.stderr)
        return 2
    if url is not None and not url.lower().startswith(("https://", "http://")):
        print(f"Error: --url must start with https:// (got {url!r})", file=sys.stderr)
        return 2

    chrome_exe = find_chrome(cfg.chrome_path)
    if chrome_exe is None:
        print("Error: Google Chrome not found. Install Chrome or set chrome_path in config.json.", file=sys.stderr)
        return 1

    profile_dir = cfg.agent_profile_dir if target == "agent" else cfg.launcher_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)
    busy = _profile_in_use(cfg, profile_dir)
    if busy:
        print(f"Error: not opening the sign-in window: {busy}.", file=sys.stderr)
        print("Stop the daemon first (Ctrl+C where `run` is running), then run this again.", file=sys.stderr)
        return 1

    if url:
        urls = [url]
    else:
        urls = (
            ["https://accounts.google.com", "https://www.kaggle.com"]
            if target == "agent"
            else ["https://www.kaggle.com/account/login"]
        )
    # Explicitly NO --remote-debugging-port so manual login runs as a normal un-debugged window.
    args = [
        str(chrome_exe),
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        *urls,
    ]
    print(f"Opening {target} Chrome profile ({profile_dir}) for manual sign-in (remote debugging disabled).")
    print("Sign in, then close the Chrome window cleanly to save your session.")
    proc = subprocess.Popen(args)
    try:
        proc.wait()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_stop(cfg: HandsConfig) -> int:
    state = HandsState.load(cfg.state_path)
    state.stopped = True
    state.save()
    live = _console_request(cfg, "POST", "/api/stop", {})
    if live is not None:
        print("STOP latched and delivered to running hands daemon.")
    else:
        print(f"STOP latched in {cfg.state_path} (daemon is not currently running).")
    return 0


def cmd_resume(cfg: HandsConfig) -> int:
    state = HandsState.load(cfg.state_path)
    state.stopped = False
    state.save()
    live = _console_request(cfg, "POST", "/api/resume", {})
    if live is not None:
        print("STOP cleared on running hands daemon.")
    else:
        print(f"STOP cleared in {cfg.state_path} (daemon is not currently running).")
    return 0


def cmd_status(cfg: HandsConfig) -> int:
    live = _console_request(cfg, "GET", "/api/state")
    if live is not None:
        conn = live.get("connection") or {}
        box = conn.get("box") or {}
        print("Daemon:   running")
        print(f"Paired:   {'yes' if live.get('paired') else 'no'}")
        print(f"STOP:     {'LATCHED' if live.get('stopped') else 'clear'}")
        print(f"Chrome:   {live.get('chrome')} ({live.get('tabs', 0)} tabs)")
        print(f"Watcher:  {conn.get('watcher')}")
        print(f"Link:     {conn.get('link')}")
        print(f"Box:      {box.get('url') or 'none'} (boot={box.get('boot') or 'none'})")
        print(f"Model:    {conn.get('model')}")
        print(f"Console:  http://127.0.0.1:{cfg.console_port}/")
        return 0

    state = HandsState.load(cfg.state_path)
    print("Daemon:   not running")
    print(f"Paired:   {'yes' if cfg.paired else 'no'}")
    print(f"STOP:     {'LATCHED' if state.stopped else 'clear'}")
    print(f"Last box: {state.last_hub_url or 'none'} (boot={state.last_boot or 'none'})")
    print(f"Config:   {cfg.config_path}")
    return 0


def cmd_open(cfg: HandsConfig) -> int:
    url = f"http://127.0.0.1:{cfg.console_port}/#t={cfg.console_token}"
    print(f"Opening console at http://127.0.0.1:{cfg.console_port}/")
    webbrowser.open(url)
    return 0


async def _run_daemon_async(cfg: HandsConfig, *, no_open: bool) -> int:
    daemon = HandsDaemon(cfg)

    async def _wait_boot(old_boot: str, timeout: float, stop_ev: asyncio.Event) -> dict[str, Any] | None:
        if daemon.link is None:
            return None
        return await daemon.link.wait_for_new_boot(old_boot, timeout=timeout, stop_event=stop_ev)

    daemon.launcher = KaggleLauncher(
        profile_dir=cfg.launcher_profile_dir,
        agent_profile_dir=cfg.agent_profile_dir,
        notebook_url_provider=lambda: cfg.kaggle_notebook_url,
        wait_boot_fn=_wait_boot,
        current_boot_provider=lambda: (daemon.link.boot_id if daemon.link else "") or daemon.state.last_boot,
        chrome_path=cfg.chrome_path,
        mode=cfg.mode,
        on_state_change=lambda st: daemon._broadcast("launcher", st),
    )

    console = ConsoleServer(daemon, port=cfg.console_port, token=cfg.console_token)
    await console.start()
    await daemon.start()

    print(f"Sabha Skydive hands running (mode={cfg.mode}, paired={'yes' if cfg.paired else 'no'}).")
    print(f"Console: http://127.0.0.1:{console.port}/  (use `python -m sabha.skydive.hands open` to reopen)")
    if not no_open:
        try:
            webbrowser.open(console.url)
        except Exception:
            pass

    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_ev.set)
            except (NotImplementedError, RuntimeError):
                pass

    try:
        await stop_ev.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await console.stop()
        await daemon.stop_daemon()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m sabha.skydive.hands",
        description="Sabha Skydive laptop hands daemon and CLI.",
    )
    parser.add_argument("--config-dir", type=Path, default=None, help="Override config directory")
    parser.add_argument("--data-dir", type=Path, default=None, help="Override data directory")
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="Start the hands daemon (agent Chrome, console, watcher, link)")
    p_run.add_argument("--mode", choices=("headless", "window"), default=None, help="Chrome display mode")
    p_run.add_argument("--no-open", action="store_true", help="Do not open the console in the browser")
    p_run.add_argument("--port", type=int, default=None, help="Override local console port")

    sub.add_parser("pair", help="Generate and store a new SKYDIVE_KEY pairing secret")

    p_login = sub.add_parser("login", help="Open Chrome visibly without CDP for manual sign-in")
    p_login.add_argument("target", choices=("agent", "launcher"), help="Which profile to sign into")
    p_login.add_argument("--url", default=None, help="Site to open for signing in, e.g. https://x.com")

    sub.add_parser("stop", help="Latch STOP immediately (persists across restarts)")
    sub.add_parser("resume", help="Clear the STOP latch")
    sub.add_parser("status", help="Show daemon, pairing, link, and STOP status")
    sub.add_parser("open", help="Open the local console in the default browser")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "run"

    cfg = HandsConfig.load(config_dir=args.config_dir, data_dir=args.data_dir, create=True)

    if cmd == "pair":
        return cmd_pair(cfg)
    if cmd == "login":
        return cmd_login(cfg, args.target, getattr(args, "url", None))
    if cmd == "stop":
        return cmd_stop(cfg)
    if cmd == "resume":
        return cmd_resume(cfg)
    if cmd == "status":
        return cmd_status(cfg)
    if cmd == "open":
        return cmd_open(cfg)
    if cmd == "run":
        if getattr(args, "mode", None):
            cfg.mode = args.mode
        if getattr(args, "port", None) is not None:
            cfg.console_port = int(args.port)
        try:
            return asyncio.run(_run_daemon_async(cfg, no_open=bool(getattr(args, "no_open", False))))
        except KeyboardInterrupt:
            return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
