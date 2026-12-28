"""Agent-owned Chrome browser controller over CDP (docs/SKYDIVE.md sections 3.4, 4, 5.1, 6).

Owns tab lifecycle (`T1`, `T2`, ...), DOM + screenshot observation, pre-action target resolution
for the policy layer, safe action execution (pointer, typing, keys, scrolling, drag, select,
navigation, tabs, dialogs, wait), and before/after change detection.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sabha.skydive.hands import keys as key_codec
from sabha.skydive.hands.cdp import (
    CDPClient,
    CDPCommandError,
    CDPDisconnected,
    CDPError,
    CDPSession,
    CDPTimeoutError,
)
from sabha.skydive.hands.chrome import ChromeProcess
from sabha.skydive.hands.policy import Policy

log = logging.getLogger(__name__)

_OBSERVER_JS_PATH = Path(__file__).with_name("observer.js")
OBSERVER_JS = _OBSERVER_JS_PATH.read_text(encoding="utf-8")

SNAP_RADIUS_PX = 12.0
DUPLICATE_CLICK_RADIUS_PX = 2.0
SCREENSHOT_TIMEOUT_S = 3.0
PIXEL_HASH_TIMEOUT_S = 1.5
NAV_LOAD_TIMEOUT_S = 8.0
SETTLE_DELAY_S = 0.28
WAIT_MAX_S = 10.0

_BUTTON_MASK = {
    "left": ("left", 1),
    "right": ("right", 2),
    "middle": ("middle", 4),
}


def is_allowed_url(url: str) -> tuple[bool, str]:
    """Hard rule (SKYDIVE.md 5.1): allow only http, https, and about:blank."""
    if not isinstance(url, str):
        return False, "URL must be a string"
    cleaned = url.strip()
    if not cleaned:
        return False, "URL is empty"
    if cleaned.lower() == "about:blank":
        return True, ""
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https"):
        if not parsed.netloc:
            return False, f"URL missing host: {cleaned!r}"
        return True, ""
    return False, f"blocked URL scheme: {scheme or 'missing'}"


def _url_domain(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def _point_to_box_distance(x: float, y: float, box: list[int | float]) -> float:
    bx, by, bw, bh = box
    dx = max(bx - x, 0.0, x - (bx + bw))
    dy = max(by - y, 0.0, y - (by + bh))
    return math.hypot(dx, dy)


def _snap_point(
    x: float,
    y: float,
    elements: list[dict[str, Any]],
    *,
    radius: float = SNAP_RADIUS_PX,
) -> tuple[float, float, dict[str, Any] | None, bool]:
    """Apply SKYDIVE.md section 4 pointer snap rules against the latest observed elements.

    Returns `(target_x, target_y, matched_element_or_None, was_snapped)`.
    - If an element's box contains `(x, y)`, keep `(x, y)` and pick the smallest containing box.
    - Else if an element's box is within `radius` px, snap to that element's box centre.
    - Else return raw `(x, y)` with `matched_element=None`.
    """
    containing: list[tuple[float, dict[str, Any]]] = []
    nearest_dist = radius + 1.0
    nearest_elem: dict[str, Any] | None = None

    for el in elements:
        box = el.get("box")
        if not box or len(box) != 4:
            continue
        bx, by, bw, bh = box
        if bw <= 0 or bh <= 0:
            continue
        if bx <= x <= bx + bw and by <= y <= by + bh:
            containing.append((bw * bh, el))
        else:
            dist = _point_to_box_distance(x, y, box)
            if dist <= radius and dist < nearest_dist:
                nearest_dist = dist
                nearest_elem = el

    if containing:
        containing.sort(key=lambda item: item[0])
        return float(x), float(y), containing[0][1], False

    if nearest_elem is not None:
        bx, by, bw, bh = nearest_elem["box"]
        return float(bx + bw / 2.0), float(by + bh / 2.0), nearest_elem, True

    return float(x), float(y), None, False


def _empty_changed() -> dict[str, Any]:
    return {
        "url": False,
        "title": False,
        "dom": False,
        "pixels": False,
        "new_tab": None,
        "dialog": False,
    }


def _fail(error: str, detail: str = "", changed: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": "failed",
        "detail": detail or error,
        "changed": changed if changed is not None else _empty_changed(),
        "error": error,
    }


@dataclass
class _TabState:
    id: str
    target_id: str
    session: CDPSession | None = None
    url: str = "about:blank"
    title: str = ""
    dialog: dict[str, str] | None = None
    dialog_event: asyncio.Event = field(default_factory=asyncio.Event)
    dialog_closed_event: asyncio.Event = field(default_factory=asyncio.Event)
    load_event: asyncio.Event = field(default_factory=asyncio.Event)
    navigated_event: asyncio.Event = field(default_factory=asyncio.Event)
    nav_started_event: asyncio.Event = field(default_factory=asyncio.Event)
    last_obs: dict[str, Any] | None = None
    last_click_point: tuple[float, float] | None = None
    last_blocked: tuple[str, str] | None = None
    attach_task: asyncio.Task[None] | None = None
    configured: bool = False
    unsubs: list[Callable[[], None]] = field(default_factory=list)


class AgentBrowser:
    """High-level async CDP controller for the dedicated agent-owned Chrome instance."""

    def __init__(
        self,
        chrome_path: str | os.PathLike[str] | None = None,
        profile_dir: str | os.PathLike[str] | None = None,
        mode: str = "headless",
        viewport: tuple[int, int] = (1280, 800),
        downloads_dir: str | os.PathLike[str] | None = None,
        uploads_dir: str | os.PathLike[str] | None = None,
        policy: Policy | None = None,
        allow_origins: Collection[str] | None = None,
    ) -> None:
        if not profile_dir:
            raise ValueError("profile_dir is required so the user's own Chrome profile is never touched")
        if mode not in ("window", "headless"):
            raise ValueError(f"mode must be 'window' or 'headless', got {mode!r}")

        self.chrome_path = chrome_path
        self.profile_dir = Path(profile_dir).expanduser().resolve()
        self.mode = mode
        self.viewport = (int(viewport[0]), int(viewport[1]))
        self.downloads_dir = (
            Path(downloads_dir).expanduser().resolve()
            if downloads_dir is not None
            else (self.profile_dir.parent / "downloads").resolve()
        )
        self.uploads_dir = (
            Path(uploads_dir).expanduser().resolve()
            if uploads_dir is not None
            else (self.profile_dir.parent / "uploads").resolve()
        )
        self._policy = policy if policy is not None else Policy()
        # Explicit per-instance test override only (never a global switch).
        self._allow_origins: frozenset[str] = frozenset(allow_origins or ())

        self._chrome: ChromeProcess | None = None
        self._cdp: CDPClient | None = None
        self._tabs: dict[str, _TabState] = {}
        self._target_to_tab: dict[str, str] = {}
        self._active_tab: str | None = None
        self._next_tab_num = 1
        self._browser_unsubs: list[Callable[[], None]] = []
        self._target_sessions: dict[str, CDPSession] = {}
        self._session_ready: dict[str, asyncio.Event] = {}
        self._guarded_sessions: set[str] = set()
        self._session_unsubs: dict[str, list[Callable[[], None]]] = {}
        self._blocked_requests: list[tuple[str, str]] = []
        self._suppressed_tasks: set[asyncio.Task[Any]] = set()
        self._started = False

    async def __aenter__(self) -> AgentBrowser:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    @property
    def chrome_pid(self) -> int | None:
        return self._chrome.pid if self._chrome else None

    @property
    def chrome_version(self) -> str:
        if not self._chrome:
            return ""
        browser = str(self._chrome.version_info.get("Browser") or "")
        return browser.split("/", 1)[-1] if "/" in browser else browser

    @property
    def active_tab(self) -> str | None:
        return self._active_tab

    @property
    def blocked_requests(self) -> list[tuple[str, str]]:
        return list(self._blocked_requests)

    def clear_blocked_requests(self) -> None:
        self._blocked_requests.clear()

    def _check_url(self, url: str) -> tuple[bool, str]:
        return self._policy.url_allowed(url, allow_origins=self._allow_origins)

    @property
    def is_running(self) -> bool:
        return self._started and self._cdp is not None and self._cdp.connected

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Launch (or reuse) the agent Chrome, connect CDP, install Fetch guard, and adopt the initial tab."""
        if self._started:
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True)

        win_size = (max(self.viewport[0], 1280), max(self.viewport[1] + 100, 900))
        self._chrome = ChromeProcess(
            profile_dir=self.profile_dir,
            chrome_path=self.chrome_path,
            mode=self.mode,
            window_size=win_size,
        )
        try:
            ws_url = await self._chrome.start()
            self._cdp = CDPClient(ws_url)
            await self._cdp.connect()

            # Deny all browser downloads (SKYDIVE.md 5.1).
            await self._cdp.send("Browser.setDownloadBehavior", {"behavior": "deny"})

            # Subscribe to target lifecycle & auto-attach events BEFORE enabling them.
            self._browser_unsubs.append(self._cdp.on("Target.attachedToTarget", self._on_target_attached))
            self._browser_unsubs.append(self._cdp.on("Target.detachedFromTarget", self._on_target_detached))
            self._browser_unsubs.append(self._cdp.on("Target.targetCreated", self._on_target_created))
            self._browser_unsubs.append(self._cdp.on("Target.targetDestroyed", self._on_target_destroyed))
            self._browser_unsubs.append(self._cdp.on("Target.targetInfoChanged", self._on_target_info_changed))

            # Pause every new target (tabs, popups, OOPIFs) at start so CDP Fetch is enabled BEFORE its first request.
            await self._cdp.send(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                timeout=10.0,
            )
            await self._cdp.send("Target.setDiscoverTargets", {"discover": True}, timeout=10.0)

            # Adopt the initial page target (or create one if Chrome has none).
            res = await self._cdp.send("Target.getTargets")
            page_targets = [
                t for t in res.get("targetInfos", []) if t.get("type") == "page"
            ]
            initial_info: dict[str, Any] | None = None
            for info in page_targets:
                if info.get("url") == "about:blank":
                    initial_info = info
                    break
            if initial_info is None and page_targets:
                initial_info = page_targets[0]

            if initial_info is None:
                created = await self._cdp.send("Target.createTarget", {"url": "about:blank"})
                target_id = str(created["targetId"])
                tab = self._register_tab(target_id, url="about:blank", title="")
            else:
                target_id = str(initial_info["targetId"])
                tab = self._register_tab(
                    target_id,
                    url=str(initial_info.get("url") or "about:blank"),
                    title=str(initial_info.get("title") or ""),
                )

            await self._configure_tab(tab)
            self._active_tab = tab.id
            self._started = True
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Close CDP and terminate only the Chrome process tree started by this instance."""
        self._started = False
        for unsub in self._browser_unsubs:
            unsub()
        self._browser_unsubs.clear()

        for unsubs in self._session_unsubs.values():
            for unsub in unsubs:
                unsub()
        self._session_unsubs.clear()
        self._guarded_sessions.clear()
        self._target_sessions.clear()
        self._session_ready.clear()

        for tab in list(self._tabs.values()):
            for unsub in tab.unsubs:
                unsub()
            tab.unsubs.clear()
            if tab.attach_task and not tab.attach_task.done():
                tab.attach_task.cancel()
        self._tabs.clear()
        self._target_to_tab.clear()
        self._active_tab = None

        for task in list(self._suppressed_tasks):
            task.cancel()
        if self._suppressed_tasks:
            await asyncio.gather(*self._suppressed_tasks, return_exceptions=True)
            self._suppressed_tasks.clear()

        cdp = self._cdp
        self._cdp = None
        chrome = self._chrome
        self._chrome = None

        if cdp is not None:
            # Ask Chrome to exit cleanly only if we own the process (not a reused instance).
            if chrome is not None and not chrome.reused and cdp.connected:
                try:
                    await cdp.send("Browser.close", timeout=2.0)
                except CDPError:
                    pass
            await cdp.close()

        if chrome is not None:
            await chrome.close()

    # ------------------------------------------------------------------ network guard & auto-attach

    def _on_target_attached(self, params: dict[str, Any]) -> None:
        if self._cdp is None:
            return
        session_id = str(params.get("sessionId") or "")
        info = params.get("targetInfo") or {}
        target_id = str(info.get("targetId") or "")
        target_type = str(info.get("type") or "")
        waiting = bool(params.get("waitingForDebugger"))
        if not session_id:
            return
        session = self._cdp.session(session_id)
        if target_id and target_type == "page" and target_id not in self._target_sessions:
            self._target_sessions[target_id] = session
        ev = self._session_ready.setdefault(session_id, asyncio.Event())
        ev.clear()
        task = asyncio.create_task(
            self._setup_attached_session(session, target_id, target_type, waiting, ev)
        )
        self._suppress_task(task)

    def _on_target_detached(self, params: dict[str, Any]) -> None:
        session_id = str(params.get("sessionId") or "")
        if not session_id:
            return
        self._guarded_sessions.discard(session_id)
        for unsub in self._session_unsubs.pop(session_id, ()):
            unsub()
        self._session_ready.pop(session_id, None)
        for tid, sess in list(self._target_sessions.items()):
            if sess.session_id == session_id:
                del self._target_sessions[tid]
        if self._cdp is not None:
            self._cdp.clear_session_listeners(session_id)

    async def _setup_attached_session(
        self,
        session: CDPSession,
        target_id: str,
        target_type: str,
        waiting: bool,
        ready_ev: asyncio.Event,
    ) -> None:
        documents = target_type in ("page", "iframe")
        guarded = not documents  # workers and the like load no documents: nothing to guard
        cancelled = False
        try:
            if documents:
                await self._install_fetch_guard(session, target_id)
                guarded = True
                try:
                    await session.send(
                        "Target.setAutoAttach",
                        {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                        timeout=5.0,
                    )
                except CDPError:
                    pass
            if target_type == "page":
                try:
                    await session.send("Page.enable", timeout=5.0)
                    await session.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5.0)
                except CDPError:
                    pass
        except CDPError as e:
            if documents and not guarded:
                log.warning("Skydive network guard did not install on %s %s: %s", target_type, target_id[:12], e)
        except asyncio.CancelledError:
            cancelled = True
        finally:
            ready_ev.set()
            if not guarded or cancelled:
                # Fail closed: a page or frame without its network guard never runs. A paused frame stays paused
                # (it never loads); a page is closed.
                if documents and not guarded and not cancelled:
                    self._blocked_requests.append(("", f"{target_type} closed: its network guard did not install"))
                    if target_type == "page" and self._cdp is not None:
                        try:
                            await self._cdp.send("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
                        except CDPError:
                            pass
            elif waiting:
                try:
                    await session.send("Runtime.runIfWaitingForDebugger", timeout=5.0)
                except CDPError:
                    pass

    async def _install_fetch_guard(self, session: CDPSession, target_id: str) -> None:
        """Install CDP Fetch Document request interception on `session` (idempotent)."""
        sid = session.session_id
        if sid in self._guarded_sessions:
            return
        unsub = session.on(
            "Fetch.requestPaused",
            lambda p: self._on_fetch_request_paused(session, target_id, p),
        )
        try:
            await session.send(
                "Fetch.enable",
                {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]},
                timeout=10.0,
            )
        except BaseException:
            unsub()  # not guarded: the next attempt (or _configure_tab) must install it again, not skip it
            raise
        self._session_unsubs.setdefault(sid, []).append(unsub)
        self._guarded_sessions.add(sid)  # only once interception is really on

    async def _on_fetch_request_paused(
        self,
        session: CDPSession,
        target_id: str,
        params: dict[str, Any],
    ) -> None:
        request_id = str(params.get("requestId") or "")
        req = params.get("request") or {}
        url = str(req.get("url") or "")
        if not request_id:
            return

        ok, reason = self._check_url(url)
        try:
            if ok:
                await session.send("Fetch.continueRequest", {"requestId": request_id}, timeout=5.0)
            else:
                self._blocked_requests.append((url, reason))
                if len(self._blocked_requests) > 200:
                    self._blocked_requests = self._blocked_requests[-200:]
                tab_id = self._target_to_tab.get(target_id)
                if tab_id and tab_id in self._tabs:
                    self._tabs[tab_id].last_blocked = (url, reason)
                log.warning("Skydive network guard blocked Document request %r: %s", url[:120], reason)
                await session.send(
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                    timeout=5.0,
                )
        except CDPError:
            pass

    # ------------------------------------------------------------------ tab management

    def _register_tab(self, target_id: str, *, url: str = "about:blank", title: str = "") -> _TabState:
        existing_id = self._target_to_tab.get(target_id)
        if existing_id and existing_id in self._tabs:
            return self._tabs[existing_id]
        tab_id = f"T{self._next_tab_num}"
        self._next_tab_num += 1
        tab = _TabState(id=tab_id, target_id=target_id, url=url, title=title)
        self._tabs[tab_id] = tab
        self._target_to_tab[target_id] = tab_id
        return tab

    async def _configure_tab(self, tab: _TabState) -> None:
        """Attach (or reuse auto-attached) CDP session, ensure Fetch/file-chooser guards, viewport/focus, observer.js."""
        assert self._cdp is not None
        if tab.configured and tab.session is not None:
            return

        session = tab.session or self._target_sessions.get(tab.target_id)
        if session is None:
            # Give auto-attach a brief moment if Target.attachedToTarget is in flight.
            for _ in range(10):
                session = self._target_sessions.get(tab.target_id)
                if session is not None:
                    break
                await asyncio.sleep(0.02)
        if session is None:
            session = await self._cdp.attach(tab.target_id, timeout=10.0)
            self._target_sessions[tab.target_id] = session

        tab.session = session
        ready_ev = self._session_ready.get(session.session_id)
        if ready_ev is not None and not ready_ev.is_set():
            try:
                await asyncio.wait_for(ready_ev.wait(), timeout=5.0)
            except TimeoutError:
                pass

        # Ensure Fetch interception & child auto-attach are active on this tab session.
        await self._install_fetch_guard(session, tab.target_id)
        try:
            await session.send(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                timeout=5.0,
            )
        except CDPError:
            pass

        # Register session event handlers before enabling Page domain so no events are missed.
        tab.unsubs.append(session.on("Page.javascriptDialogOpening", lambda p: self._on_dialog_open(tab, p)))
        tab.unsubs.append(session.on("Page.javascriptDialogClosed", lambda p: self._on_dialog_closed(tab, p)))
        tab.unsubs.append(session.on("Page.loadEventFired", lambda _p: tab.load_event.set()))
        tab.unsubs.append(session.on("Page.frameStartedLoading", lambda p: self._on_frame_started(tab, p)))
        tab.unsubs.append(session.on("Page.frameNavigated", lambda p: self._on_frame_navigated(tab, p)))
        tab.unsubs.append(
            session.on("Page.navigatedWithinDocument", lambda p: self._on_navigated_within_doc(tab, p))
        )
        tab.unsubs.append(
            session.on("Page.fileChooserOpened", lambda _p: log.info("Intercepted and suppressed file chooser dialog"))
        )

        vw, vh = self.viewport
        await session.send("Page.enable", timeout=10.0)
        await session.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=10.0)
        await session.send("Runtime.enable", timeout=10.0)
        await session.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": vw, "height": vh, "deviceScaleFactor": 1, "mobile": False},
            timeout=10.0,
        )
        await session.send("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=10.0)
        await session.send("Page.addScriptToEvaluateOnNewDocument", {"source": OBSERVER_JS}, timeout=10.0)
        # Also inject into the current document in case it already loaded before we attached.
        try:
            await session.send("Runtime.evaluate", {"expression": OBSERVER_JS}, timeout=5.0)
        except CDPError:
            pass
        tab.configured = True

    def _on_target_created(self, params: dict[str, Any]) -> None:
        info = params.get("targetInfo") or {}
        if info.get("type") != "page":
            return
        target_id = str(info.get("targetId") or "")
        opener_id = str(info.get("openerId") or "")
        if not target_id or target_id in self._target_to_tab:
            return
        # Auto-adopt only pages opened by an existing agent-owned tab.
        if opener_id and opener_id in self._target_to_tab:
            tab = self._register_tab(
                target_id,
                url=str(info.get("url") or "about:blank"),
                title=str(info.get("title") or ""),
            )
            self._active_tab = tab.id
            tab.attach_task = asyncio.create_task(self._adopt_opened_tab(tab))
            self._suppress_task(tab.attach_task)

    async def _adopt_opened_tab(self, tab: _TabState) -> None:
        try:
            await self._configure_tab(tab)
            # Only wait for load if the document has not already finished loading before attach.
            ready = await self._eval_json(
                tab,
                "({state: String(document.readyState || ''), url: String(location.href || '')})",
                timeout=2.0,
            )
            already_ready = (
                isinstance(ready, dict)
                and ready.get("state") == "complete"
                and ready.get("url") not in ("", "about:blank")
            )
            if not already_ready and not tab.load_event.is_set() and tab.url not in ("", "about:blank"):
                try:
                    await asyncio.wait_for(tab.load_event.wait(), timeout=3.0)
                except TimeoutError:
                    pass
        except (CDPError, asyncio.CancelledError):
            pass

    def _on_target_destroyed(self, params: dict[str, Any]) -> None:
        target_id = str(params.get("targetId") or "")
        tab_id = self._target_to_tab.pop(target_id, None)
        if not tab_id:
            return
        tab = self._tabs.pop(tab_id, None)
        if tab is not None:
            for unsub in tab.unsubs:
                unsub()
            tab.unsubs.clear()
            if tab.session is not None and self._cdp is not None:
                self._cdp.clear_session_listeners(tab.session.session_id)
        if self._active_tab == tab_id:
            self._active_tab = next(iter(self._tabs), None)

    def _on_target_info_changed(self, params: dict[str, Any]) -> None:
        info = params.get("targetInfo") or {}
        target_id = str(info.get("targetId") or "")
        tab_id = self._target_to_tab.get(target_id)
        if not tab_id or tab_id not in self._tabs:
            return
        tab = self._tabs[tab_id]
        if "url" in info:
            tab.url = str(info["url"] or "")
        if "title" in info:
            tab.title = str(info["title"] or "")

    def _on_dialog_open(self, tab: _TabState, params: dict[str, Any]) -> None:
        tab.dialog = {
            "type": str(params.get("type") or "alert"),
            "message": str(params.get("message") or ""),
        }
        tab.dialog_closed_event.clear()
        tab.dialog_event.set()

    def _on_dialog_closed(self, tab: _TabState, _params: dict[str, Any]) -> None:
        tab.dialog = None
        tab.dialog_event.clear()
        tab.dialog_closed_event.set()

    def _on_frame_started(self, tab: _TabState, params: dict[str, Any]) -> None:
        # Track top-level navigation start so click-induced navigations wait for loadEventFired.
        if params.get("frameId") == tab.target_id:
            tab.nav_started_event.set()
            tab.load_event.clear()

    def _on_frame_navigated(self, tab: _TabState, params: dict[str, Any]) -> None:
        frame = params.get("frame") or {}
        if not frame.get("parentId"):
            url = str(frame.get("url") or "")
            if url:
                tab.url = url
            tab.last_obs = None
            tab.last_click_point = None
            tab.navigated_event.set()

    def _on_navigated_within_doc(self, tab: _TabState, params: dict[str, Any]) -> None:
        if params.get("frameId") == tab.target_id:
            url = str(params.get("url") or "")
            if url:
                tab.url = url
            tab.navigated_event.set()

    def _suppress_task(self, task: asyncio.Task[Any]) -> None:
        self._suppressed_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._suppressed_tasks.discard(t)
            if not t.cancelled():
                _ = t.exception()

        task.add_done_callback(_done)

    async def _get_tab(self, tab_id: str | None = None) -> _TabState:
        if not self._started or self._cdp is None:
            raise RuntimeError("AgentBrowser has not been started")
        tid = tab_id or self._active_tab
        if not tid or tid not in self._tabs:
            raise KeyError(f"Unknown agent tab: {tid!r}")
        tab = self._tabs[tid]
        if tab.attach_task is not None and not tab.attach_task.done():
            await tab.attach_task
        if tab.session is None:
            await self._configure_tab(tab)
        return tab

    # ------------------------------------------------------------------ public API

    async def tabs(self) -> list[dict[str, Any]]:
        """List all agent-owned tabs with live URL, title, and active flag."""
        if not self._started or self._cdp is None:
            raise RuntimeError("AgentBrowser has not been started")
        # Sync url/title from browser-level Target.getTargets (safe even if a tab has an alert open).
        try:
            res = await self._cdp.send("Target.getTargets", timeout=5.0)
            by_target = {
                str(t["targetId"]): t for t in res.get("targetInfos", []) if "targetId" in t
            }
            for tab in self._tabs.values():
                info = by_target.get(tab.target_id)
                if info is not None:
                    tab.url = str(info.get("url") or tab.url)
                    tab.title = str(info.get("title") or tab.title)
        except CDPError:
            pass

        ordered = sorted(self._tabs.values(), key=lambda t: int(t.id[1:]))
        return [
            {
                "id": t.id,
                "url": t.url,
                "title": t.title,
                "active": t.id == self._active_tab,
            }
            for t in ordered
        ]

    async def new_tab(self, url: str = "about:blank") -> str:
        """Open a new agent-owned tab at `url` (policy-allowed http/https/about:blank only) and activate it."""
        if not self._started or self._cdp is None:
            raise RuntimeError("AgentBrowser has not been started")
        ok, reason = self._check_url(url)
        if not ok:
            raise ValueError(reason)

        # Create at about:blank first so emulation and observer.js are installed before loading `url`.
        created = await self._cdp.send("Target.createTarget", {"url": "about:blank"}, timeout=10.0)
        target_id = str(created["targetId"])
        tab = self._register_tab(target_id, url="about:blank", title="")
        await self._configure_tab(tab)
        self._active_tab = tab.id

        cleaned = url.strip()
        if cleaned.lower() != "about:blank":
            await self._navigate_tab(tab, cleaned)
        return tab.id

    async def observe(
        self,
        tab: str | None = None,
        shot: bool = True,
        max_elems: int = 150,
    ) -> dict[str, Any]:
        """Observe a tab: interactive DOM elements, viewport, screenshot, tabs, and dialog state.

        Returns the `obs` body of docs/SKYDIVE.md section 3.4 without `"t"` / `"re"`.
        """
        t = await self._get_tab(tab)
        tabs_list = await self.tabs()
        vw, vh = self.viewport

        elements: list[dict[str, Any]] = []
        viewport: dict[str, Any] = {
            "w": vw,
            "h": vh,
            "dpr": 1,
            "scroll_x": 0,
            "scroll_y": 0,
            "doc_h": vh,
        }
        frames: dict[str, int] = {"cross_origin": 0}

        if t.dialog is None:
            dom_obs = await self._call_observer(t, f"observe({int(max_elems)})", timeout=10.0)
            if isinstance(dom_obs, dict):
                elements = dom_obs.get("elements") or []
                viewport = dom_obs.get("viewport") or viewport
                frames = dom_obs.get("frames") or frames
            # Read live URL and title directly from the document when unblocked.
            meta = await self._eval_json(
                t,
                "({url: String(location.href || ''), title: String(document.title || '')})",
                timeout=5.0,
            )
            if isinstance(meta, dict):
                if meta.get("url"):
                    t.url = str(meta["url"])
                t.title = str(meta.get("title") or "")
                for entry in tabs_list:
                    if entry["id"] == t.id:
                        entry["url"] = t.url
                        entry["title"] = t.title

        shot_obj: dict[str, Any] | None = None
        shot_error: str | None = None
        if shot:
            shot_obj, shot_error = await self._capture_screenshot(t, timeout=SCREENSHOT_TIMEOUT_S)

        obs: dict[str, Any] = {
            "tab": t.id,
            "url": t.url,
            "title": t.title,
            "viewport": viewport,
            "shot": shot_obj,
            "elements": elements,
            "tabs": tabs_list,
            "dialog": dict(t.dialog) if t.dialog is not None else None,
            "frames": frames,
            "ts": time.time(),
        }
        if shot_error:
            obs["shot_error"] = shot_error

        t.last_obs = obs
        # Fresh observation clears the duplicate-click guard.
        t.last_click_point = None
        return obs

    async def resolve(self, action: dict[str, Any]) -> dict[str, Any]:
        """Resolve page context and target element for `action` BEFORE execution (policy hook).

        Returns:
            {"url", "domain", "tab", "target", "form_submit_text", "in_composer"}
        """
        t = await self._get_tab(action.get("tab"))
        await self.tabs()

        kind = str(action.get("kind") or "")
        target: dict[str, Any] | None = None
        form_submit_text: str | None = None
        in_composer = False

        if t.dialog is None:
            if kind in ("click", "hover", "type", "select", "select_option"):
                if action.get("id") is not None:
                    raw = await self._call_observer(
                        t, f"describe({int(action['id'])})", timeout=5.0
                    )
                    if isinstance(raw, dict):
                        target = raw
                elif action.get("x") is not None and action.get("y") is not None:
                    x = float(action["x"])
                    y = float(action["y"])
                    obs_elems = (t.last_obs or {}).get("elements") or []
                    tx, ty, _matched, _snapped = _snap_point(x, y, obs_elems)
                    raw = await self._call_observer(
                        t, f"elementAt({json.dumps(tx)}, {json.dumps(ty)})", timeout=5.0
                    )
                    if isinstance(raw, dict):
                        target = raw
                elif kind == "type":
                    raw = await self._call_observer(t, "activeElement()", timeout=5.0)
                    if isinstance(raw, dict):
                        target = raw
            elif kind == "press":
                raw = await self._call_observer(t, "activeElement()", timeout=5.0)
                if isinstance(raw, dict):
                    target = raw

        if isinstance(target, dict):
            form_submit_text = target.get("form_submit_text")
            in_composer = bool(target.get("in_composer"))

        return {
            "url": t.url,
            "domain": _url_domain(t.url),
            "tab": t.id,
            "target": target,
            "form_submit_text": form_submit_text,
            "in_composer": in_composer,
        }

    async def act(self, action: dict[str, Any]) -> dict[str, Any]:
        """Execute one browser action and return the SKYDIVE.md 3.4 result body."""
        if not isinstance(action, dict) or not action.get("kind"):
            return _fail("action missing 'kind'")

        kind = str(action["kind"])
        if kind == "select_option":
            kind = "select"

        if kind == "new_tab":
            return await self._act_new_tab(action)
        if kind == "switch_tab":
            return await self._act_switch_tab(action)
        if kind == "close_tab":
            return await self._act_close_tab(action)

        try:
            tab = await self._get_tab(action.get("tab"))
        except KeyError as exc:
            return _fail(str(exc))

        if kind == "dialog":
            return await self._act_dialog(tab, action)

        # If a JS dialog is blocking the tab, other actions cannot interact with the DOM.
        if tab.dialog is not None and kind not in ("wait",):
            return _fail(f"a JavaScript {tab.dialog['type']} dialog is open; handle it with 'dialog' first")

        # Snapshot pre-action state for change detection.
        before = await self._snapshot_state(tab)
        tabs_before = set(self._tabs.keys())
        tab.dialog_event.clear()
        tab.nav_started_event.clear()

        try:
            if kind == "click":
                status, detail, error = await self._do_click(tab, action)
            elif kind == "hover":
                status, detail, error = await self._do_hover(tab, action)
            elif kind == "type":
                status, detail, error = await self._do_type(tab, action)
            elif kind == "press":
                status, detail, error = await self._do_press(tab, action)
            elif kind == "scroll":
                status, detail, error = await self._do_scroll(tab, action)
            elif kind == "drag":
                status, detail, error = await self._do_drag(tab, action)
            elif kind == "select":
                status, detail, error = await self._do_select(tab, action)
            elif kind == "navigate":
                status, detail, error = await self._do_navigate(tab, action)
            elif kind == "back":
                status, detail, error = await self._do_history(tab, -1)
            elif kind == "forward":
                status, detail, error = await self._do_history(tab, +1)
            elif kind == "reload":
                status, detail, error = await self._do_reload(tab)
            elif kind == "wait":
                status, detail, error = await self._do_wait(tab, action)
            else:
                return _fail(f"unsupported action kind: {kind!r}")
        except asyncio.CancelledError:
            raise
        except CDPError as exc:
            return _fail(str(exc))

        if status != "done":
            return _fail(error or detail, detail=detail)

        # Settle so post-action DOM/pixel/navigation/new-tab changes are observable.
        if kind not in ("navigate", "back", "forward", "reload", "wait"):
            if tab.dialog is None:
                if tab.nav_started_event.is_set() and not tab.load_event.is_set():
                    await self._wait_load_or_dialog(tab, timeout=NAV_LOAD_TIMEOUT_S)
                else:
                    await asyncio.sleep(SETTLE_DELAY_S)

        # If a new tab was opened (e.g. target=_blank), ensure it is attached before returning.
        new_tab_ids = [tid for tid in self._tabs if tid not in tabs_before]
        new_tab_id = new_tab_ids[-1] if new_tab_ids else None
        if new_tab_id is not None:
            new_tab_state = self._tabs.get(new_tab_id)
            if new_tab_state is not None and new_tab_state.attach_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(new_tab_state.attach_task), timeout=5.0)
                except (TimeoutError, CDPError):
                    pass

        changed = await self._diff_state(tab, before, new_tab_id=new_tab_id)
        return {
            "status": "done",
            "detail": detail,
            "changed": changed,
            "error": "",
        }

    # ------------------------------------------------------------------ action implementations

    async def _resolve_pointer_target(
        self,
        tab: _TabState,
        action: dict[str, Any],
    ) -> tuple[float, float, dict[str, Any] | None, str | None]:
        """Resolve target coordinates and run the pre-action `elementAt` page-changed check.

        Returns `(tx, ty, target_desc, error_or_None)`.
        """
        obs_elems = (tab.last_obs or {}).get("elements") or []

        if action.get("id") is not None:
            elem_id = int(action["id"])
            expected = next((e for e in obs_elems if e.get("id") == elem_id), None)
            if tab.last_obs is not None and expected is None:
                return 0.0, 0.0, None, "page changed"

            live = await self._call_observer(tab, f"describe({elem_id})", timeout=5.0)
            if not isinstance(live, dict) or not live.get("visible"):
                return 0.0, 0.0, None, "page changed"

            box = await self._call_observer(tab, f"scrollIntoViewIfNeeded({elem_id})", timeout=5.0)
            if not isinstance(box, list) or len(box) != 4 or box[2] <= 0 or box[3] <= 0:
                return 0.0, 0.0, None, "page changed"

            tx = float(box[0] + box[2] / 2.0)
            ty = float(box[1] + box[3] / 2.0)
            under = await self._call_observer(
                tab, f"elementAt({json.dumps(tx)}, {json.dumps(ty)})", timeout=5.0
            )
            if not isinstance(under, dict) or under.get("id") != elem_id:
                return 0.0, 0.0, None, "page changed"
            if expected is not None:
                if under.get("tag") != expected.get("tag"):
                    return 0.0, 0.0, None, "page changed"
                exp_name = expected.get("name") or ""
                if exp_name and under.get("name") != exp_name:
                    return 0.0, 0.0, None, "page changed"
            return tx, ty, under, None

        if action.get("x") is None or action.get("y") is None:
            return 0.0, 0.0, None, "pointer action requires 'id' or both 'x' and 'y'"

        raw_x = float(action["x"])
        raw_y = float(action["y"])
        tx, ty, expected, _snapped = _snap_point(raw_x, raw_y, obs_elems)
        under = await self._call_observer(
            tab, f"elementAt({json.dumps(tx)}, {json.dumps(ty)})", timeout=5.0
        )

        if expected is not None:
            if not isinstance(under, dict):
                return 0.0, 0.0, None, "page changed"
            if under.get("id") != expected.get("id") or under.get("tag") != expected.get("tag"):
                return 0.0, 0.0, None, "page changed"
            exp_name = expected.get("name") or ""
            if exp_name and under.get("name") != exp_name:
                return 0.0, 0.0, None, "page changed"
        elif tab.last_obs is not None and isinstance(under, dict) and under.get("interactive"):
            # An interactive element appeared at a point that had none during the last observation.
            return 0.0, 0.0, None, "page changed"

        return tx, ty, under if isinstance(under, dict) else None, None

    async def _dispatch_click(
        self,
        tab: _TabState,
        x: float,
        y: float,
        *,
        button: str = "left",
        clicks: int = 1,
    ) -> None:
        assert tab.session is not None
        btn_name, btn_mask = _BUTTON_MASK[button]
        await tab.session.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0},
            timeout=5.0,
        )
        for click_count in range(1, clicks + 1):
            pressed = False
            dialog_opened = False
            try:
                # From the moment mousePressed is on the wire the button may be down in Chrome, even if this
                # task is cancelled before the reply arrives: the finally block must release it then too.
                pressed = True
                dialog_opened = await self._send_dialog_safe(
                    tab,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mousePressed",
                        "x": x,
                        "y": y,
                        "button": btn_name,
                        "buttons": btn_mask,
                        "clickCount": click_count,
                    },
                    timeout=5.0,
                )
                pressed = not dialog_opened
                if dialog_opened:
                    break
                dialog_opened = await self._send_dialog_safe(
                    tab,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": x,
                        "y": y,
                        "button": btn_name,
                        "buttons": 0,
                        "clickCount": click_count,
                    },
                    timeout=5.0,
                )
                pressed = False
                if dialog_opened:
                    break
            finally:
                # Guarantee a cancelled task or error never leaves a mouse button stuck down.
                if pressed and tab.dialog is None and self._cdp is not None and self._cdp.connected:
                    try:
                        await asyncio.shield(
                            tab.session.send(
                                "Input.dispatchMouseEvent",
                                {
                                    "type": "mouseReleased",
                                    "x": x,
                                    "y": y,
                                    "button": btn_name,
                                    "buttons": 0,
                                    "clickCount": click_count,
                                },
                                timeout=1.0,
                            )
                        )
                    except Exception:
                        pass

    async def _do_click(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        button = str(action.get("button") or "left").lower()
        if button not in _BUTTON_MASK:
            return "failed", "", f"unsupported mouse button: {button!r}"
        clicks = int(action.get("clicks") or 1)
        if clicks not in (1, 2, 3):
            return "failed", "", f"invalid clicks count: {clicks!r}"

        tx, ty, target, err = await self._resolve_pointer_target(tab, action)
        if err is not None:
            return "failed", err, err

        # Refuse a second click at the same point with no observation in between.
        if tab.last_click_point is not None:
            lx, ly = tab.last_click_point
            if math.hypot(tx - lx, ty - ly) <= DUPLICATE_CLICK_RADIUS_PX:
                msg = "refused duplicate click at same point without observe in between"
                return "failed", msg, msg

        tab.last_click_point = (tx, ty)
        await self._dispatch_click(tab, tx, ty, button=button, clicks=clicks)

        desc = _format_target(target, action.get("element"))
        detail = f"clicked {desc} at ({round(tx)},{round(ty)})"
        return "done", detail, ""

    async def _do_hover(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        assert tab.session is not None
        tx, ty, target, err = await self._resolve_pointer_target(tab, action)
        if err is not None:
            return "failed", err, err
        await tab.session.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": tx, "y": ty, "button": "none", "buttons": 0},
            timeout=5.0,
        )
        desc = _format_target(target, action.get("element"))
        return "done", f"hovered {desc} at ({round(tx)},{round(ty)})", ""

    async def _do_type(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        assert tab.session is not None
        text = str(action.get("text") if action.get("text") is not None else "")
        clear = bool(action.get("clear", False))
        submit = bool(action.get("submit", False))

        target_id: int | None = None
        target: dict[str, Any] | None = None

        if action.get("id") is not None:
            target_id = int(action["id"])
            tx, ty, target, err = await self._resolve_pointer_target(tab, action)
            if err is not None:
                return "failed", err, err
            focused = await self._call_observer(tab, f"focus({target_id})", timeout=5.0)
            if not focused:
                await self._dispatch_click(tab, tx, ty)
        elif action.get("x") is not None and action.get("y") is not None:
            tx, ty, target, err = await self._resolve_pointer_target(tab, action)
            if err is not None:
                return "failed", err, err
            await self._dispatch_click(tab, tx, ty)
            if isinstance(target, dict) and target.get("id") is not None:
                target_id = int(target["id"])
        else:
            active = await self._call_observer(tab, "activeElement()", timeout=5.0)
            if isinstance(active, dict):
                target = active
                if active.get("id") is not None:
                    target_id = int(active["id"])

        is_password = bool(isinstance(target, dict) and target.get("is_password"))

        if clear:
            await self._dispatch_key_combo(tab, "Control+A")
            await self._dispatch_key_combo(tab, "Delete")

        if text:
            await tab.session.send("Input.insertText", {"text": text}, timeout=5.0)

        # Read field back before submit (submit may clear or navigate the form).
        mismatch_note = ""
        readback = await self._call_observer(
            tab,
            f"readValue({'null' if target_id is None else target_id})",
            timeout=5.0,
        )
        if isinstance(readback, str):
            matched = (readback == text) if clear else (text in readback)
            if not matched:
                if is_password:
                    mismatch_note = f" (readback length mismatch: expected>={len(text)}, got {len(readback)})"
                else:
                    mismatch_note = f" (readback mismatch: field has {readback!r})"

        if submit and tab.dialog is None:
            await self._dispatch_key_combo(tab, "Enter")

        desc = _format_target(target, action.get("element"))
        shown = "•••" if is_password else repr(text if len(text) <= 60 else text[:57] + "...")
        detail = f"typed {shown} into {desc}{mismatch_note}"
        return "done", detail, ""

    async def _dispatch_key_combo(self, tab: _TabState, combo: str) -> bool:
        """Dispatch a key combo; returns True if a JS dialog opened mid-combo. Releases held keys on cancel."""
        assert tab.session is not None
        events = key_codec.key_events(combo)
        held_downs: list[dict[str, Any]] = []
        try:
            for ev in events:
                if ev.get("type") == "rawKeyDown":
                    held_downs.append(ev)
                elif ev.get("type") == "keyUp":
                    for i in range(len(held_downs) - 1, -1, -1):
                        if held_downs[i].get("key") == ev.get("key"):
                            held_downs.pop(i)
                            break
                dialog_opened = await self._send_dialog_safe(
                    tab, "Input.dispatchKeyEvent", ev, timeout=5.0
                )
                if dialog_opened:
                    held_downs.clear()
                    return True
            return False
        finally:
            if held_downs and tab.dialog is None and self._cdp is not None and self._cdp.connected:
                for down in reversed(held_downs):
                    rel = {
                        "type": "keyUp",
                        "modifiers": 0,
                        "key": down.get("key", ""),
                        "code": down.get("code", ""),
                        "windowsVirtualKeyCode": down.get("windowsVirtualKeyCode", 0),
                        "nativeVirtualKeyCode": down.get("nativeVirtualKeyCode", 0),
                    }
                    try:
                        await asyncio.shield(
                            tab.session.send("Input.dispatchKeyEvent", rel, timeout=1.0)
                        )
                    except Exception:
                        pass

    async def _do_press(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        combo = str(action.get("keys") or "")
        try:
            key_codec.key_events(combo)
        except ValueError as exc:
            return "failed", str(exc), str(exc)
        await self._dispatch_key_combo(tab, combo)
        return "done", f"pressed {combo}", ""

    async def _do_scroll(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        assert tab.session is not None
        vw, vh = self.viewport
        x = float(action.get("x") if action.get("x") is not None else vw / 2.0)
        y = float(action.get("y") if action.get("y") is not None else vh / 2.0)

        if "dx" in action or "dy" in action:
            dx = float(action.get("dx") or 0.0)
            dy = float(action.get("dy") or 0.0)
        elif "direction" in action:
            direction = str(action["direction"]).lower()
            amount = max(0.25, min(5.0, float(action.get("amount", 0.8))))
            dx, dy = 0.0, 0.0
            if direction == "down":
                dy = vh * amount
            elif direction == "up":
                dy = -vh * amount
            elif direction == "right":
                dx = vw * amount
            elif direction == "left":
                dx = -vw * amount
            else:
                return "failed", "", f"invalid scroll direction: {direction!r}"
        else:
            return "failed", "", "scroll requires dx/dy or direction"

        await tab.session.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy},
            timeout=5.0,
        )
        return "done", f"scrolled ({round(dx)},{round(dy)}) at ({round(x)},{round(y)})", ""

    async def _do_drag(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        assert tab.session is not None
        for key in ("from_x", "from_y", "to_x", "to_y"):
            if action.get(key) is None:
                return "failed", "", f"drag missing {key!r}"
        fx, fy = float(action["from_x"]), float(action["from_y"])
        tx, ty = float(action["to_x"]), float(action["to_y"])
        steps = max(2, min(40, int(action.get("steps") or 10)))

        await tab.session.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": fx, "y": fy, "button": "none", "buttons": 0},
            timeout=5.0,
        )
        pressed = False
        try:
            pressed = True  # set before sending: a cancel during the send must still release the button
            await tab.session.send(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": fx, "y": fy, "button": "left", "buttons": 1, "clickCount": 1},
                timeout=5.0,
            )
            for i in range(1, steps + 1):
                frac = i / steps
                ix = fx + (tx - fx) * frac
                iy = fy + (ty - fy) * frac
                await tab.session.send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": ix, "y": iy, "button": "left", "buttons": 1},
                    timeout=5.0,
                )
                await asyncio.sleep(0.015)
            await tab.session.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": tx, "y": ty, "button": "left", "buttons": 0, "clickCount": 1},
                timeout=5.0,
            )
            pressed = False
        finally:
            if pressed and self._cdp is not None and self._cdp.connected:
                try:
                    await asyncio.shield(
                        tab.session.send(
                            "Input.dispatchMouseEvent",
                            {
                                "type": "mouseReleased",
                                "x": tx,
                                "y": ty,
                                "button": "left",
                                "buttons": 0,
                                "clickCount": 1,
                            },
                            timeout=1.0,
                        )
                    )
                except Exception:
                    pass
        return "done", f"dragged ({round(fx)},{round(fy)}) -> ({round(tx)},{round(ty)})", ""

    async def _do_select(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        option = action.get("option")
        if option is None:
            return "failed", "", "select action missing 'option'"

        _tx, _ty, target, err = await self._resolve_pointer_target(tab, action)
        if err is not None:
            return "failed", err, err

        target_id = action.get("id")
        if target_id is None and isinstance(target, dict):
            target_id = target.get("id")
        if target_id is None:
            return "failed", "", "select target has no observed element id; observe first"

        res = await self._call_observer(
            tab,
            f"setSelect({int(target_id)}, {json.dumps(str(option))})",
            timeout=5.0,
        )
        if not isinstance(res, dict) or not res.get("ok"):
            err_msg = (res or {}).get("error", "select failed") if isinstance(res, dict) else "select failed"
            return "failed", err_msg, err_msg
        return "done", f"selected {res.get('text', option)!r}", ""

    async def _navigate_tab(self, tab: _TabState, url: str) -> str | None:
        """Navigate `tab` to a validated URL and wait for load or dialog. Returns error or None."""
        assert tab.session is not None
        tab.load_event.clear()
        tab.navigated_event.clear()
        tab.dialog_event.clear()
        tab.last_blocked = None
        res = await tab.session.send("Page.navigate", {"url": url}, timeout=10.0)
        if res.get("errorText"):
            if tab.last_blocked is not None:
                b_url, b_reason = tab.last_blocked
                return f"blocked navigation to {b_url}: {b_reason} ({res['errorText']})"
            return f"navigation error: {res['errorText']}"
        await self._wait_load_or_dialog(tab, timeout=NAV_LOAD_TIMEOUT_S)
        if tab.last_blocked is not None:
            b_url, b_reason = tab.last_blocked
            return f"blocked navigation to {b_url}: {b_reason}"
        return None

    async def _do_navigate(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        url = str(action.get("url") or "").strip()
        ok, reason = self._check_url(url)
        if not ok:
            return "failed", reason, reason
        err = await self._navigate_tab(tab, url)
        if err is not None:
            return "failed", err, err
        return "done", f"navigated to {url}", ""

    async def _do_history(self, tab: _TabState, delta: int) -> tuple[str, str, str]:
        assert tab.session is not None
        hist = await tab.session.send("Page.getNavigationHistory", timeout=5.0)
        idx = int(hist.get("currentIndex", 0)) + delta
        entries = hist.get("entries") or []
        if idx < 0 or idx >= len(entries):
            msg = "no previous history entry" if delta < 0 else "no next history entry"
            return "failed", msg, msg
        entry = entries[idx]
        target_url = str(entry.get("url") or "")
        ok, reason = self._check_url(target_url)
        if not ok:
            return "failed", reason, reason
        tab.load_event.clear()
        tab.navigated_event.clear()
        tab.dialog_event.clear()
        tab.last_blocked = None
        await tab.session.send("Page.navigateToHistoryEntry", {"entryId": entry["id"]}, timeout=10.0)
        await self._wait_load_or_dialog(tab, timeout=NAV_LOAD_TIMEOUT_S, accept_bfcache=True)
        if tab.last_blocked is not None:
            b_url, b_reason = tab.last_blocked
            msg = f"blocked navigation to {b_url}: {b_reason}"
            return "failed", msg, msg
        label = "back" if delta < 0 else "forward"
        return "done", f"navigated {label} to {target_url}", ""

    async def _do_reload(self, tab: _TabState) -> tuple[str, str, str]:
        assert tab.session is not None
        tab.load_event.clear()
        tab.dialog_event.clear()
        tab.last_blocked = None
        await tab.session.send("Page.reload", timeout=10.0)
        await self._wait_load_or_dialog(tab, timeout=NAV_LOAD_TIMEOUT_S)
        return "done", f"reloaded {tab.url}", ""

    async def _act_new_tab(self, action: dict[str, Any]) -> dict[str, Any]:
        url = str(action.get("url") or "about:blank").strip()
        ok, reason = self._check_url(url)
        if not ok:
            return _fail(reason)
        try:
            tid = await self.new_tab(url)
        except (ValueError, CDPError) as exc:
            return _fail(str(exc))
        changed = _empty_changed()
        changed["new_tab"] = tid
        changed["url"] = True
        changed["dom"] = True
        changed["pixels"] = True
        return {
            "status": "done",
            "detail": f"opened tab {tid} at {url}",
            "changed": changed,
            "error": "",
        }

    async def _act_switch_tab(self, action: dict[str, Any]) -> dict[str, Any]:
        assert self._cdp is not None
        tab_id = str(action.get("tab") or "")
        if tab_id not in self._tabs:
            return _fail(f"unknown agent tab: {tab_id!r}")
        tab = await self._get_tab(tab_id)
        prev_active = self._active_tab
        await self._cdp.send("Target.activateTarget", {"targetId": tab.target_id}, timeout=5.0)
        self._active_tab = tab.id
        changed = _empty_changed()
        switched = prev_active != tab.id
        changed["url"] = switched
        changed["title"] = switched
        changed["pixels"] = switched
        return {
            "status": "done",
            "detail": f"switched to tab {tab.id}",
            "changed": changed,
            "error": "",
        }

    async def _act_close_tab(self, action: dict[str, Any]) -> dict[str, Any]:
        assert self._cdp is not None
        tab_id = str(action.get("tab") or self._active_tab or "")
        if tab_id not in self._tabs:
            return _fail(f"unknown agent tab: {tab_id!r}")

        # Keep Chrome alive by opening a fresh about:blank tab before closing the sole remaining tab.
        replacement: str | None = None
        if len(self._tabs) == 1:
            replacement = await self.new_tab("about:blank")

        tab = self._tabs[tab_id]
        target_id = tab.target_id
        await self._cdp.send("Target.closeTarget", {"targetId": target_id}, timeout=5.0)
        # Clean up locally in case Target.targetDestroyed arrives slightly later.
        self._on_target_destroyed({"targetId": target_id})

        changed = _empty_changed()
        changed["new_tab"] = replacement
        return {
            "status": "done",
            "detail": f"closed tab {tab_id}",
            "changed": changed,
            "error": "",
        }

    async def _act_dialog(self, tab: _TabState, action: dict[str, Any]) -> dict[str, Any]:
        assert tab.session is not None
        if tab.dialog is None:
            return _fail("no JavaScript dialog is open")
        accept = bool(action.get("accept", True))
        dlg_type = tab.dialog["type"]
        params: dict[str, Any] = {"accept": accept}
        if action.get("text") is not None:
            params["promptText"] = str(action["text"])

        before_url = tab.url
        before_title = tab.title
        tab.dialog_closed_event.clear()
        try:
            await tab.session.send("Page.handleJavaScriptDialog", params, timeout=5.0)
        except CDPError as exc:
            return _fail(str(exc))

        try:
            await asyncio.wait_for(tab.dialog_closed_event.wait(), timeout=2.0)
        except TimeoutError:
            tab.dialog = None
        await asyncio.sleep(0.15)

        await self.tabs()
        changed = _empty_changed()
        changed["dialog"] = True
        changed["url"] = tab.url != before_url
        changed["title"] = tab.title != before_title
        changed["dom"] = True
        verb = "accepted" if accept else "dismissed"
        return {
            "status": "done",
            "detail": f"{verb} {dlg_type} dialog",
            "changed": changed,
            "error": "",
        }

    async def _do_wait(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        seconds = max(0.0, min(WAIT_MAX_S, float(action.get("seconds", 1.0))))
        until_text = action.get("until_text")
        if not until_text:
            await asyncio.sleep(seconds)
            return "done", f"waited {seconds:.2f}s", ""

        needle = str(until_text)
        deadline = time.monotonic() + max(0.2, seconds)
        while True:
            if tab.dialog is None:
                found = await self._call_observer(
                    tab, f"hasText({json.dumps(needle)})", timeout=3.0
                )
                if found:
                    return "done", f"found text {needle!r}", ""
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"timed out after {seconds:.1f}s waiting for text {needle!r}"
                return "failed", msg, msg
            await asyncio.sleep(min(0.15, remaining))

    # ------------------------------------------------------------------ state & helpers

    async def _wait_load_or_dialog(
        self,
        tab: _TabState,
        *,
        timeout: float,
        accept_bfcache: bool = False,
    ) -> None:
        """Wait for Page.loadEventFired or a JS dialog.

        When `accept_bfcache` is True (history back/forward), Chrome may restore the page from
        BFcache and fire `Page.frameNavigated` without `Page.loadEventFired`; in that case
        `document.readyState == 'complete'` lets us return immediately instead of waiting 8s.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or tab.load_event.is_set() or tab.dialog is not None:
                break
            tasks = {
                asyncio.create_task(tab.load_event.wait()),
                asyncio.create_task(tab.dialog_event.wait()),
            }
            nav_task: asyncio.Task[bool] | None = None
            if accept_bfcache and not tab.navigated_event.is_set():
                nav_task = asyncio.create_task(tab.navigated_event.wait())
                tasks.add(nav_task)
            try:
                done, pending = await asyncio.wait(
                    tasks,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for t in tasks:
                    t.cancel()
                raise

            if not done or tab.load_event.is_set() or tab.dialog is not None:
                break
            if nav_task is not None and nav_task in done:
                # Check whether BFcache already restored a complete document.
                try:
                    ready = await self._eval_json(tab, "String(document.readyState || '')", timeout=1.0)
                    if ready == "complete":
                        break
                except CDPError:
                    pass
        if tab.dialog is None:
            await asyncio.sleep(0.12)

    async def _send_dialog_safe(
        self,
        tab: _TabState,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = 10.0,
    ) -> bool:
        """Send a CDP command while racing against `Page.javascriptDialogOpening`.

        Chrome blocks `Input.dispatchMouseEvent` / `Input.dispatchKeyEvent` replies while a
        synchronous `alert()`/`confirm()`/`prompt()` is open. Racing against `dialog_event`
        prevents a 15s timeout and lets `act()` immediately report `changed.dialog = True`.
        """
        assert tab.session is not None
        cmd_task = asyncio.create_task(tab.session.send(method, params, timeout=timeout))
        dlg_task = asyncio.create_task(tab.dialog_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {cmd_task, dlg_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if dlg_task in done and tab.dialog is not None:
                self._suppress_task(cmd_task)
                return True
            dlg_task.cancel()
            try:
                await dlg_task
            except asyncio.CancelledError:
                pass
            await cmd_task
            return tab.dialog is not None
        except asyncio.CancelledError:
            cmd_task.cancel()
            dlg_task.cancel()
            raise

    async def _eval_json(self, tab: _TabState, expr: str, *, timeout: float = 10.0) -> Any:
        assert tab.session is not None
        res = await tab.session.send(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": False},
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text") or "JS exception"
            raise CDPError(f"Runtime.evaluate error: {text}")
        return (res.get("result") or {}).get("value")

    async def _call_observer(self, tab: _TabState, call_expr: str, *, timeout: float = 10.0) -> Any:
        """Call `window.__skydive.<call_expr>`, injecting observer.js on demand if absent."""
        wrapped = (
            f"(typeof window.__skydive === 'object' && window.__skydive "
            f"? window.__skydive.{call_expr} : '__SKYDIVE_MISSING__')"
        )
        val = await self._eval_json(tab, wrapped, timeout=timeout)
        if val == "__SKYDIVE_MISSING__":
            assert tab.session is not None
            await tab.session.send("Runtime.evaluate", {"expression": OBSERVER_JS}, timeout=5.0)
            val = await self._eval_json(tab, f"window.__skydive.{call_expr}", timeout=timeout)
        return val

    async def _capture_screenshot(
        self,
        tab: _TabState,
        *,
        timeout: float = SCREENSHOT_TIMEOUT_S,
    ) -> tuple[dict[str, Any] | None, str | None]:
        assert tab.session is not None
        vw, vh = self.viewport
        try:
            res = await tab.session.send(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 70, "fromSurface": True},
                timeout=timeout,
            )
            b64 = res.get("data")
            if not isinstance(b64, str) or not b64:
                return None, "empty screenshot data"
            return {"mime": "image/jpeg", "b64": b64, "w": vw, "h": vh}, None
        except (CDPTimeoutError, CDPCommandError, CDPDisconnected, CDPError) as exc:
            return None, str(exc)

    async def _pixel_hash(self, tab: _TabState, scroll_x: float = 0.0, scroll_y: float = 0.0) -> str | None:
        """Hash a tiny (0.1x scale) JPEG of the current viewport for fast pixel-change detection."""
        assert tab.session is not None
        vw, vh = self.viewport
        try:
            res = await tab.session.send(
                "Page.captureScreenshot",
                {
                    "format": "jpeg",
                    "quality": 30,
                    "clip": {
                        "x": float(scroll_x),
                        "y": float(scroll_y),
                        "width": float(vw),
                        "height": float(vh),
                        "scale": 0.1,
                    },
                    "fromSurface": True,
                },
                timeout=PIXEL_HASH_TIMEOUT_S,
            )
            data = res.get("data")
            if isinstance(data, str) and data:
                return hashlib.sha256(data.encode("ascii")).hexdigest()
        except CDPError:
            pass
        return None

    async def _snapshot_state(self, tab: _TabState) -> dict[str, Any]:
        url = tab.url
        title = tab.title
        dom: int | None = None
        scroll_x = 0.0
        scroll_y = 0.0

        if tab.dialog is None:
            try:
                info = await self._eval_json(
                    tab,
                    "({url: String(location.href || ''), title: String(document.title || ''), "
                    "sx: Number(window.scrollX || 0), sy: Number(window.scrollY || 0)})",
                    timeout=3.0,
                )
                if isinstance(info, dict):
                    url = str(info.get("url") or url)
                    title = str(info.get("title") or title)
                    scroll_x = float(info.get("sx") or 0.0)
                    scroll_y = float(info.get("sy") or 0.0)
                    tab.url = url
                    tab.title = title
                cnt = await self._call_observer(tab, "mutationCount()", timeout=3.0)
                if isinstance(cnt, int):
                    dom = cnt
            except CDPError:
                pass

        pixels = None if tab.dialog is not None else await self._pixel_hash(tab, scroll_x, scroll_y)
        return {
            "url": url,
            "title": title,
            "dom": dom,
            "pixels": pixels,
            "dialog": dict(tab.dialog) if tab.dialog is not None else None,
        }

    async def _diff_state(
        self,
        tab: _TabState,
        before: dict[str, Any],
        *,
        new_tab_id: str | None = None,
    ) -> dict[str, Any]:
        after = await self._snapshot_state(tab)
        url_changed = after["url"] != before["url"]
        title_changed = after["title"] != before["title"]
        dom_changed = url_changed or (
            before["dom"] is not None
            and after["dom"] is not None
            and after["dom"] != before["dom"]
        )
        pixels_changed = (
            before["pixels"] is not None
            and after["pixels"] is not None
            and after["pixels"] != before["pixels"]
        )
        dialog_changed = after["dialog"] != before["dialog"]
        return {
            "url": url_changed,
            "title": title_changed,
            "dom": dom_changed,
            "pixels": pixels_changed,
            "new_tab": new_tab_id,
            "dialog": dialog_changed,
        }


def _format_target(target: dict[str, Any] | None, fallback: Any = None) -> str:
    if isinstance(target, dict):
        tag = target.get("tag") or target.get("role") or "element"
        name = target.get("name") or ""
        if name:
            return f"<{tag}> {name!r}"
        return f"<{tag}>"
    if fallback:
        return str(fallback)
    return "target"
