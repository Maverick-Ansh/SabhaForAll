"""Locate, launch, reuse, and terminate the dedicated agent-owned Chrome instance.

Hard safety invariants (docs/SKYDIVE.md sections 5.1 & 6):
- Never touches the user's Chrome or default user-data-dir; `--user-data-dir` is mandatory.
- Always passes `--disable-gpu` so the laptop GPU is never used.
- Binds CDP to 127.0.0.1 via `--remote-debugging-port=0` and reads `<profile>/DevToolsActivePort`.
- Reuses an already-running instance for the same profile only if `/json/version` confirms the
  exact browser WebSocket path from `DevToolsActivePort`.
- `close()` terminates ONLY the process tree that this `ChromeProcess` started.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger(__name__)

DEVTOOLS_PORT_FILE = "DevToolsActivePort"
DEFAULT_WINDOW_SIZE = (1280, 900)


def _default_user_chrome_profiles() -> set[Path]:
    """Known OS default Chrome User Data directories that the agent must never touch."""
    profiles: set[Path] = set()
    home = Path.home()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            profiles.add((Path(local) / "Google" / "Chrome" / "User Data").resolve())
        profiles.add((home / "AppData" / "Local" / "Google" / "Chrome" / "User Data").resolve())
    elif sys.platform == "darwin":
        profiles.add((home / "Library" / "Application Support" / "Google" / "Chrome").resolve())
    else:
        profiles.add((home / ".config" / "google-chrome").resolve())
        profiles.add((home / ".config" / "chromium").resolve())
    return profiles


def find_chrome(chrome_path: str | os.PathLike[str] | None = None) -> Path | None:
    """Return the path to a Chrome/Chromium executable, or None if not installed.

    If `chrome_path` is explicitly provided and does not exist, raises `FileNotFoundError`.
    """
    if chrome_path is not None:
        explicit = Path(chrome_path).expanduser()
        if not explicit.is_file():
            raise FileNotFoundError(f"Configured Chrome executable not found: {explicit}")
        return explicit

    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_var)
            if base:
                candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
        for fallback in (
            Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ):
            if fallback not in candidates:
                candidates.append(fallback)
        for name in ("chrome.exe", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    elif sys.platform == "darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            ]
        )
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def build_chrome_args(
    chrome_exe: Path,
    profile_dir: Path,
    *,
    mode: str = "headless",
    window_size: tuple[int, int] = DEFAULT_WINDOW_SIZE,
) -> list[str]:
    """Construct the exact Chrome CLI flags specified in docs/SKYDIVE.md section 6."""
    if mode not in ("window", "headless"):
        raise ValueError(f"mode must be 'window' or 'headless', got {mode!r}")
    w, h = int(window_size[0]), int(window_size[1])
    args = [
        str(chrome_exe),
        f"--user-data-dir={profile_dir}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-gpu",
        "--deny-permission-prompts",
        "--hide-crash-restore-bubble",  # a hard stop must not leave a "Restore pages?" bubble over the page
        f"--window-size={w},{h}",
    ]
    if mode == "headless":
        args.append("--headless=new")
    else:
        args.append("--start-maximized")
    args.append("about:blank")
    return args


def read_devtools_active_port(profile_dir: Path) -> tuple[int, str] | None:
    """Parse `<profile_dir>/DevToolsActivePort` -> `(port, ws_path)` or None if missing/invalid."""
    port_file = profile_dir / DEVTOOLS_PORT_FILE
    try:
        text = port_file.read_text(encoding="utf-8", errors="strict")
    except OSError:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    try:
        port = int(lines[0])
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    ws_path = lines[1]
    if not ws_path.startswith("/"):
        return None
    return port, ws_path


async def probe_devtools(port: int, expected_ws_path: str, *, timeout: float = 2.0) -> dict[str, Any] | None:
    """Query `http://127.0.0.1:<port>/json/version` and verify it matches `expected_ws_path`.

    Checking the browser GUID path ensures we never accidentally attach to an unrelated process
    that later bound the same ephemeral port after a previous Chrome exited.
    """
    url = f"http://127.0.0.1:{port}/json/version"
    try:
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                info = await resp.json(content_type=None)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    ws_url = str(info.get("webSocketDebuggerUrl") or "")
    expected_url = f"ws://127.0.0.1:{port}{expected_ws_path}"
    # Accept either exact match or matching path on 127.0.0.1/localhost.
    if ws_url == expected_url or ws_url.endswith(expected_ws_path):
        return info
    return None


def is_headless(info: dict[str, Any]) -> bool:
    """True when a /json/version answer comes from a headless Chrome.

    --headless=new reports "Browser": "Chrome/159..." like a window does; only its default User-Agent says
    "HeadlessChrome/159...".
    """
    return "headlesschrome/" in str(info.get("User-Agent") or "").lower()


async def close_devtools_browser(ws_url: str, *, timeout: float = 5.0) -> None:
    """Ask the Chrome behind `ws_url` to quit (CDP Browser.close). Only ever used on the agent's own profile."""
    try:
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.ws_connect(ws_url, max_msg_size=0) as ws:
                await ws.send_json({"id": 1, "method": "Browser.close"})
                try:
                    await asyncio.wait_for(ws.receive(), timeout=timeout)
                except (TimeoutError, asyncio.TimeoutError):
                    pass
    except Exception:
        pass


class ChromeProcess:
    """Lifecycle manager for the dedicated agent-owned Chrome instance."""

    def __init__(
        self,
        *,
        profile_dir: str | os.PathLike[str],
        chrome_path: str | os.PathLike[str] | None = None,
        mode: str = "headless",
        window_size: tuple[int, int] = DEFAULT_WINDOW_SIZE,
    ) -> None:
        if not profile_dir:
            raise ValueError("profile_dir must be explicitly specified")
        resolved_profile = Path(profile_dir).expanduser().resolve()
        if resolved_profile in _default_user_chrome_profiles():
            raise ValueError(f"Refusing to use the user's default Chrome profile: {resolved_profile}")
        if mode not in ("window", "headless"):
            raise ValueError(f"mode must be 'window' or 'headless', got {mode!r}")

        self.profile_dir = resolved_profile
        self.chrome_path = chrome_path
        self.mode = mode
        self.window_size = window_size

        self._proc: subprocess.Popen[bytes] | None = None
        self.pid: int | None = None
        self.port: int | None = None
        self.ws_url: str | None = None
        self.version_info: dict[str, Any] = {}
        self.reused: bool = False

    def is_alive(self) -> bool:
        """True if we own a running subprocess (or are attached to a reused instance)."""
        if self._proc is not None:
            return self._proc.poll() is None
        return self.reused and self.ws_url is not None

    def exit_code(self) -> int | None:
        """Return the owned subprocess exit code if it has exited, else None."""
        if self._proc is None:
            return None
        return self._proc.poll()

    def process_alive(self) -> bool | None:
        """Return True/False for an owned subprocess, or None when not owned."""
        if self._proc is None:
            return None
        return self._proc.poll() is None

    async def start(self, *, timeout: float = 15.0) -> str:
        """Reuse a live Chrome for `profile_dir` or launch a new one; returns browser WS URL."""
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        # 1. Reuse already-running Chrome for this profile if DevToolsActivePort is live.
        existing = read_devtools_active_port(self.profile_dir)
        if existing is not None:
            port, ws_path = existing
            info = await probe_devtools(port, ws_path, timeout=min(2.0, timeout))
            if info is not None and is_headless(info) != (self.mode == "headless"):
                # A leftover agent Chrome in the other mode (say headless, when a window was asked for): reusing it
                # would leave the user with no window. Close it and launch the mode that was asked for.
                log.info("Agent Chrome on 127.0.0.1:%d is %s; restarting it as %s", port,
                         "headless" if is_headless(info) else "a window", self.mode)
                await close_devtools_browser(f"ws://127.0.0.1:{port}{ws_path}")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and await probe_devtools(port, ws_path, timeout=1.0) is not None:
                    await asyncio.sleep(0.25)
                info = None
            if info is not None:
                self.port = port
                self.ws_url = f"ws://127.0.0.1:{port}{ws_path}"
                self.version_info = info
                self.reused = True
                self.pid = None
                log.info("Reusing existing agent Chrome on 127.0.0.1:%d", port)
                return self.ws_url
            # Stale DevToolsActivePort from a dead process: remove so we wait for the fresh file.
            try:
                (self.profile_dir / DEVTOOLS_PORT_FILE).unlink()
            except OSError:
                pass

        # 2. Launch a fresh Chrome instance.
        chrome_exe = find_chrome(self.chrome_path)
        if chrome_exe is None:
            raise FileNotFoundError(
                "Google Chrome not found. Install Chrome or pass chrome_path explicitly."
            )

        args = build_chrome_args(
            chrome_exe,
            self.profile_dir,
            mode=self.mode,
            window_size=self.window_size,
        )
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            # Prevent any flashing console window and isolate process group.
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            # New session so close() can signal the entire process group cleanly.
            popen_kwargs["start_new_session"] = True

        self._proc = subprocess.Popen(args, **popen_kwargs)
        self.pid = self._proc.pid
        self.reused = False

        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    raise RuntimeError(
                        f"Chrome exited immediately with code {self._proc.returncode} before writing {DEVTOOLS_PORT_FILE}"
                    )
                parsed = read_devtools_active_port(self.profile_dir)
                if parsed is not None:
                    port, ws_path = parsed
                    remaining = max(0.2, deadline - time.monotonic())
                    info = await probe_devtools(port, ws_path, timeout=min(2.0, remaining))
                    if info is not None:
                        self.port = port
                        self.ws_url = f"ws://127.0.0.1:{port}{ws_path}"
                        self.version_info = info
                        return self.ws_url
                await asyncio.sleep(0.1)
            raise TimeoutError(
                f"Timed out after {timeout:.1f}s waiting for Chrome DevToolsActivePort in {self.profile_dir}"
            )
        except BaseException:
            await self.close()
            raise

    async def close(self, *, graceful_timeout: float = 3.0) -> None:
        """Terminate ONLY the Chrome process tree started by this `ChromeProcess`."""
        proc = self._proc
        pid = self.pid
        self._proc = None
        self.pid = None
        self.port = None
        self.ws_url = None
        self.reused = False

        if proc is None or pid is None:
            return

        # Give graceful shutdown (e.g. Browser.close sent by AgentBrowser) a chance to exit cleanly.
        if proc.poll() is None:
            deadline = time.monotonic() + graceful_timeout
            while time.monotonic() < deadline and proc.poll() is None:
                await asyncio.sleep(0.05)

        if proc.poll() is None:
            await asyncio.to_thread(_kill_process_tree, proc, pid)
        else:
            # Reap exit status.
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass


def _kill_process_tree(proc: subprocess.Popen[bytes], pid: int) -> None:
    """Kill only the specified spawned process and its descendants."""
    if sys.platform == "win32":
        # `taskkill /T /F` kills the spawned browser process and all its renderer/utility children
        # without touching any other Chrome instance running on the machine.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5.0,
                check=False,
            )
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
    else:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
