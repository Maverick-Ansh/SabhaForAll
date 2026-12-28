"""Sabha Skydive laptop hands daemon core (docs/SKYDIVE.md sections 3.4, 5, 6).

Coordinates:
- Policy engine (`policy.Policy`) & persistent STOP latch (`config.HandsState`)
- Agent Chrome (`browser.AgentBrowser`)
- Outbound authenticated link (`link.LinkClient`)
- Local approvals (laptop-only, 300 s wait, re-resolve target right before execution)
- Task grant management (console auto-grant by client_id; UI tasks require local Accept unless `accept_ui_tasks`)
- One-at-a-time action execution, obs_id freshness enforcement, request-id result caching
- Sanitized JSONL action logging (`<home>/SabhaSkydive/logs/actions.jsonl`)
- Event fanout for the local console UI
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sabha.skydive import protocol
from sabha.skydive.hands.browser import AgentBrowser
from sabha.skydive.hands.config import HandsConfig, HandsState
from sabha.skydive.hands.link import LinkClient
from sabha.skydive.hands.policy import Policy, PolicyContext, _action_signature, looks_like_card_number, looks_like_secret_token

log = logging.getLogger("sabha.skydive.hands.daemon")

APPROVAL_TIMEOUT_S = 300.0
OFFER_TIMEOUT_S = 900.0
BROWSER_WATCHDOG_S = 3.0
RESULT_CACHE_MAX = 500
RECENT_LOGS_MAX = 200
MAX_TASKS_KEPT = 100
DOWNLOAD_LOG_MAX_PER_MIN = 30
DOWNLOAD_LOG_WINDOW_S = 60.0


class _BrowserStartError(RuntimeError):
    """Raised when on-demand relaunch of the managed agent Chrome fails."""


@dataclass
class _TaskGrant:
    task_id: str
    text: str
    origin: str
    policy_ctx: PolicyContext = field(default_factory=PolicyContext)
    granted_at: float = field(default_factory=time.time)
    last_action_ended_at: float | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _LatestObs:
    obs_id: str
    tab: str
    url: str
    ts: float
    used: bool = False


@dataclass
class _PendingOffer:
    id: str
    req_id: str
    task_id: str
    text: str
    created: float
    future: asyncio.Future[tuple[bool, str]]

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "text": self.text,
            "created": self.created,
        }


@dataclass
class _PendingApproval:
    id: str
    req_id: str
    task_id: str
    approval: dict[str, Any]
    future: asyncio.Future[str]

    def public(self) -> dict[str, Any]:
        return dict(self.approval)


def _sanitize_url(url: str) -> str:
    """Keep scheme + host + path (drop query/fragment/credentials) for logs and approval summaries."""
    if not url or url == "about:blank":
        return url
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if not host:
            return ""
        netloc = f"[{host}]" if ":" in host else host
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        return f"{parts.scheme}://{netloc}{parts.path}"
    except ValueError:
        return ""


def _is_sensitive_type(action: dict[str, Any], resolved: dict[str, Any] | None) -> bool:
    if str(action.get("kind") or "") != "type":
        return False
    target = (resolved or {}).get("target") if isinstance(resolved, dict) else None
    if isinstance(target, dict):
        if target.get("is_password") or str(target.get("type") or "").lower() == "password":
            return True
        ac = str(target.get("autocomplete") or "").lower()
        if "cc-" in ac or "one-time-code" in ac or "password" in ac:
            return True
    text = str(action.get("text") or "")
    if looks_like_card_number(text) or looks_like_secret_token(text) is not None:
        return True
    return False


def _sanitize_action(action: dict[str, Any], resolved: dict[str, Any] | None = None) -> dict[str, Any]:
    out = dict(action)
    if _is_sensitive_type(action, resolved):
        out["text"] = "<redacted>"
    return out


def _format_approval_target(action: dict[str, Any], resolved: dict[str, Any] | None) -> str:
    res = resolved if isinstance(resolved, dict) else {}
    target = res.get("target") if isinstance(res.get("target"), dict) else None
    kind = str(action.get("kind") or "")
    if isinstance(target, dict):
        role = target.get("role") or target.get("tag") or "element"
        name = target.get("name") or target.get("text") or ""
        if name:
            return f"{role} '{name}'"
        return str(role)
    if kind in ("navigate", "new_tab"):
        return _sanitize_url(str(action.get("url") or ""))
    if action.get("element"):
        return str(action["element"])
    return kind or "action"


def _target_identity(resolved: dict[str, Any] | None) -> dict[str, Any]:
    """Canonical identity snapshot compared before and after approval."""
    res = resolved if isinstance(resolved, dict) else {}
    target = res.get("target") if isinstance(res.get("target"), dict) else None
    t_ident: dict[str, Any] | None = None
    if target is not None:
        t_ident = {
            "id": target.get("id"),
            "tag": target.get("tag"),
            "role": target.get("role"),
            "name": target.get("name"),
            "type": target.get("type"),
            "href": target.get("href"),
            "form_submit_text": target.get("form_submit_text"),
            "is_password": bool(target.get("is_password")),
        }
    return {
        "tab": res.get("tab"),
        "url": res.get("url"),
        "target": t_ident,
    }


def _empty_changed() -> dict[str, Any]:
    return {
        "url": False,
        "title": False,
        "dom": False,
        "pixels": False,
        "new_tab": None,
        "dialog": False,
    }


def _describe_browser_down(info: dict[str, Any] | None) -> str:
    if not isinstance(info, dict):
        return "browser is not running"
    code = info.get("exit_code")
    if code == 0:
        return "Chrome exited normally (its last window was closed or it was told to quit)"
    if code is not None:
        return f"Chrome exited with code {code}"
    if info.get("process_alive") is True and info.get("cdp_connected") is False:
        return "the DevTools connection dropped while Chrome kept running"
    if info.get("reused") and info.get("cdp_connected") is False:
        return "the DevTools connection dropped while attached to a reused Chrome"
    return "browser is not running"


class HandsDaemon:
    """Core daemon orchestrating browser, policy, link, approvals, launcher, and console."""

    def __init__(
        self,
        config: HandsConfig,
        *,
        policy: Policy | None = None,
        state: HandsState | None = None,
        browser: Any | None = None,
        allow_origins: Collection[str] | None = None,
        allow_http_loopback: bool = False,
        use_watcher: bool = True,
        approval_timeout_s: float = APPROVAL_TIMEOUT_S,
        offer_timeout_s: float = OFFER_TIMEOUT_S,
        ping_s: float = protocol.PING_S,
        dead_s: float = protocol.DEAD_S,
        handshake_timeout_s: float = 10.0,
        auth_fail_pause_s: float = 300.0,
        backoff_base_s: float = 1.0,
        backoff_max_s: float = 30.0,
        manage_browser: bool = True,
        browser_watchdog_s: float = BROWSER_WATCHDOG_S,
        min_action_gap_s: float | None = None,
    ) -> None:
        self.config = config
        self.state = state if state is not None else HandsState.load(config.state_path)
        self.policy = (
            policy
            if policy is not None
            else Policy.load(config.policy_path, create=True, stopped=self.state.stopped)
        )
        self.policy.stopped = self.state.stopped

        self._allow_origins: frozenset[str] = frozenset(allow_origins or ())
        self._allow_http_loopback = allow_http_loopback
        self._use_watcher = use_watcher
        self.approval_timeout_s = float(approval_timeout_s)
        self.offer_timeout_s = float(offer_timeout_s)
        self._manage_browser = manage_browser
        self._browser_watchdog_s = float(browser_watchdog_s)
        gap_val = config.min_action_gap_s if min_action_gap_s is None else min_action_gap_s
        self.min_action_gap_s = max(0.0, float(gap_val))

        if browser is not None:
            self.browser = browser
        else:
            self.browser = AgentBrowser(
                chrome_path=config.chrome_path,
                profile_dir=config.agent_profile_dir,
                mode=config.mode,
                policy=self.policy,
                allow_origins=self._allow_origins,
                show_actions=config.show_actions,
                download_max_mb=config.download_max_mb,
                on_download_event=self._on_download_event,
                settle_quiet_s=config.settle_quiet_s,
                settle_cap_s=config.settle_cap_s,
            )

        self.link: LinkClient | None = None
        key_bytes = config.get_key_bytes()
        if key_bytes is not None:
            self.link = LinkClient(
                key_bytes,
                on_frame=self._on_hub_frame,
                on_connected=self._on_link_connected,
                on_disconnected=self._on_link_disconnected,
                on_state_change=self._on_link_state_change,
                caps_provider=self._caps,
                ntfy_server=config.ntfy_server,
                hub_url_override=config.hub_url_override,
                cached_url=self.state.last_hub_url,
                cached_boot=self.state.last_boot,
                cached_ts=self.state.last_ts,
                allow_http_loopback=allow_http_loopback,
                use_watcher=use_watcher,
                ping_s=ping_s,
                dead_s=dead_s,
                handshake_timeout_s=handshake_timeout_s,
                auth_fail_pause_s=auth_fail_pause_s,
                backoff_base_s=backoff_base_s,
                backoff_max_s=backoff_max_s,
            )

        self.launcher: Any | None = None  # Attached by CLI/caller (KaggleLauncher)
        self.model_state: str = "unknown"  # unknown | ready | loading | down | running (what the console shows)
        self._hub_model: str = ""  # the model's state as the hub last reported it ("model" frames)
        self._task_running = False

        self._pending_client_ids: set[str] = set()
        self._grants: dict[str, _TaskGrant] = {}
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._pending_offers: dict[str, _PendingOffer] = {}
        self._pending_approvals: dict[str, _PendingApproval] = {}
        self._latest_obs: dict[str, _LatestObs] = {}
        self._result_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._recent_logs: list[dict[str, Any]] = []
        self._last_screenshot: bytes | None = None
        self._last_screenshot_ts: float = 0.0

        self._browser_lock = asyncio.Lock()
        self._browser_restarts: int = 0
        self._last_chrome_status: str = self._chrome_status()
        self._dl_log_window_start: float = 0.0
        self._dl_log_count: int = 0
        self._dl_log_suppressed: int = 0
        self._dl_log_max_per_window: int = DOWNLOAD_LOG_MAX_PER_MIN
        self._dl_log_window_s: float = DOWNLOAD_LOG_WINDOW_S
        self._act_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        if self.state.stopped:
            self._stop_event.set()
        self._current_act_task: asyncio.Task[Any] | None = None
        self._current_act_task_id: str = ""
        self._worker_tasks: set[asyncio.Task[Any]] = set()
        self._event_queues: set[asyncio.Queue[dict[str, Any]]] = set()
        self._started = False

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._manage_browser and not getattr(self.browser, "is_running", False):
            await self.browser.start()
        self._last_chrome_status = self._chrome_status()
        if self.link is not None:
            self.link.start()
        if self._browser_watchdog_s > 0:
            self._spawn(self._browser_watchdog_loop(), name="browser-watchdog")
        self._broadcast("state", self.public_state())

    async def stop_daemon(self) -> None:
        """Gracefully shut down the daemon (does NOT alter the STOP latch)."""
        self._started = False
        self._stop_event.set()
        for g in list(self._grants.values()):
            g.stop_event.set()
        self._revoke_exec_download(None)
        if self.launcher is not None and hasattr(self.launcher, "abort"):
            try:
                await self.launcher.abort()
            except Exception:
                pass
        if self.link is not None:
            await self.link.stop()
        # Cancel pending approvals, offers, and background workers.
        for ap in list(self._pending_approvals.values()):
            if not ap.future.done():
                ap.future.set_result("expired")
        self._pending_approvals.clear()
        for off in list(self._pending_offers.values()):
            if not off.future.done():
                off.future.set_result((False, "daemon shutting down"))
        self._pending_offers.clear()
        for t in list(self._worker_tasks):
            t.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
            self._worker_tasks.clear()
        if self._manage_browser:
            await self.browser.close()

    def _spawn(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._worker_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._worker_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.exception("daemon worker %s failed: %r", name, exc)

        task.add_done_callback(_done)
        return task

    def _revoke_exec_download(self, task_id: str | None = None) -> None:
        revoke_fn = getattr(self.browser, "revoke_executable_download", None)
        if callable(revoke_fn):
            revoke_fn(task_id)

    def _browser_lifecycle_info(self) -> dict[str, Any] | None:
        fn = getattr(self.browser, "lifecycle_info", None)
        if not callable(fn):
            return None
        try:
            info = fn()
        except Exception:
            return None
        return dict(info) if isinstance(info, dict) else None

    def _clear_browser_session_state(self) -> None:
        """Drop daemon caches and in-flight act bookkeeping bound to the dead Chrome session."""
        self._revoke_exec_download(None)
        self._latest_obs.clear()
        act_task = self._current_act_task
        if act_task is not None and not act_task.done():
            act_task.cancel()
        self._current_act_task = None
        self._current_act_task_id = ""
        self._last_screenshot = None
        self._last_screenshot_ts = 0.0

    async def _ensure_browser(self) -> None:
        """Ensure the managed agent Chrome is running, relaunching it once on demand if it died."""
        if not self._manage_browser:
            return
        if getattr(self.browser, "is_running", False):
            return
        async with self._browser_lock:
            if getattr(self.browser, "is_running", False):
                return
            if self.state.stopped:
                return
            self._revoke_exec_download(None)
            previous_lifecycle = self._browser_lifecycle_info()
            try:
                try:
                    await self.browser.close()
                except Exception:
                    log.debug("ignoring error closing stale browser before relaunch", exc_info=True)
                self._clear_browser_session_state()
                await self.browser.start()
            except Exception as exc:
                self._last_chrome_status = self._chrome_status()
                self.send_status()
                self._broadcast("state", self.public_state())
                reason = str(exc).strip() or type(exc).__name__
                raise _BrowserStartError(f"the agent Chrome could not be started: {reason}") from exc

            self._browser_restarts += 1
            self._last_chrome_status = self._chrome_status()
            relaunch_entry: dict[str, Any] = {"event": "browser.relaunch", "restarts": self._browser_restarts}
            if previous_lifecycle is not None:
                relaunch_entry["previous"] = previous_lifecycle
            self._log_action(relaunch_entry)
            self.send_status()
            self._broadcast("state", self.public_state())

    async def _browser_watchdog_loop(self) -> None:
        """Periodically notice if agent Chrome died while idle and report status without relaunching."""
        try:
            while self._started:
                await asyncio.sleep(self._browser_watchdog_s)
                if not self._started:
                    return
                self._roll_download_log_window(time.monotonic())
                if self._browser_lock.locked():
                    continue
                cur = self._chrome_status()
                if cur != self._last_chrome_status:
                    prev = self._last_chrome_status
                    self._last_chrome_status = cur
                    if prev == "up" and cur == "down":
                        info = self._browser_lifecycle_info()
                        down_entry: dict[str, Any] = {"event": "browser.down"}
                        if info is not None:
                            down_entry.update(info)
                        down_entry["why"] = _describe_browser_down(info)
                        self._log_action(down_entry)
                        self._broadcast("log", self._recent_logs[-1])
                    self.send_status()
                    self._broadcast("state", self.public_state())
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------ capabilities & status

    def _caps(self) -> dict[str, Any]:
        return {
            "desktop": False,
            "chrome": getattr(self.browser, "chrome_version", "") or "unknown",
        }

    def _chrome_status(self) -> str:
        return "up" if getattr(self.browser, "is_running", False) else "down"

    def _tab_count(self) -> int:
        tabs_attr = getattr(self.browser, "_tabs", None)
        if isinstance(tabs_attr, dict):
            return len(tabs_attr)
        return 0

    def send_status(self) -> None:
        if self.link is None or not self.link.connected:
            return
        chrome_status = self._chrome_status()
        self._last_chrome_status = chrome_status
        self.link.send(
            {
                "t": "status",
                "stopped": bool(self.state.stopped),
                "chrome": chrome_status,
                "tabs": self._tab_count(),
                "caps": self._caps(),
            }
        )

    def _on_link_connected(self, session_id: str, boot_id: str, url: str) -> None:
        self.state.last_hub_url = url
        self.state.last_boot = boot_id
        self.state.last_ts = time.time()
        self.state.save()
        self.send_status()
        self._broadcast("state", self.public_state())

    def _on_link_disconnected(self, _reason: str) -> None:
        self.model_state = "unknown"
        self._hub_model, self._task_running = "", False
        # Invalidate pending UI offers on disconnect (hub will not wait for stale session).
        for off in list(self._pending_offers.values()):
            if not off.future.done():
                off.future.set_result((False, "link disconnected"))
        self._broadcast("state", self.public_state())

    def _on_link_state_change(self) -> None:
        self._broadcast("connection", self.connection_state())

    def connection_state(self) -> dict[str, Any]:
        if self.link is None:
            return {
                "watcher": "unpaired",
                "watcher_error": "",
                "link": "unpaired",
                "link_error": "not paired (run: python -m sabha.skydive.hands pair)",
                "box": {"url": self.config.hub_url_override or self.state.last_hub_url, "boot": self.state.last_boot, "session": ""},
                "model": "unknown",
            }
        snap = self.link.connection_snapshot()
        snap["model"] = self.model_state
        return snap

    def public_state(self) -> dict[str, Any]:
        key_bytes = self.config.get_key_bytes()
        downloads_dir = str(getattr(self.browser, "downloads_dir", (self.config.data_dir / "downloads").resolve()))
        recent_dl_fn = getattr(self.browser, "recent_downloads", None)
        downloads = recent_dl_fn(limit=20) if callable(recent_dl_fn) else []
        return {
            "paired": self.config.paired,
            "topic": protocol.topic(key_bytes) if key_bytes else "",
            "stopped": bool(self.state.stopped),
            "chrome": self._chrome_status(),
            "browser_restarts": self._browser_restarts,
            "tabs": self._tab_count(),
            "mode": self.config.mode,
            "accept_ui_tasks": bool(self.config.accept_ui_tasks),
            "hub_url_override": self.config.hub_url_override,
            "kaggle_notebook_url": self.config.kaggle_notebook_url,
            "connection": self.connection_state(),
            "tasks": list(self._tasks.values()),
            "pending_approvals": [ap.public() for ap in self._pending_approvals.values()],
            "pending_offers": [off.public() for off in self._pending_offers.values()],
            "launcher": self.launcher.public_state() if self.launcher is not None else {"state": "idle"},
            "has_live_shot": self._last_screenshot is not None,
            "downloads_dir": downloads_dir,
            "downloads": downloads,
            "log": list(self._recent_logs[-80:]),
        }

    def _roll_download_log_window(self, now: float) -> None:
        if self._dl_log_window_start == 0.0:
            return
        if (now - self._dl_log_window_start) < self._dl_log_window_s:
            return
        if self._dl_log_suppressed > 0:
            count = self._dl_log_suppressed
            self._dl_log_suppressed = 0
            self._log_action({"event": "download.suppressed", "count": count})
            self._broadcast("log", self._recent_logs[-1])
        self._dl_log_window_start = 0.0
        self._dl_log_count = 0

    def _on_download_event(self, event_name: str, record: dict[str, Any]) -> None:
        now = time.monotonic()
        self._roll_download_log_window(now)
        if self._dl_log_window_start == 0.0:
            self._dl_log_window_start = now
        if event_name in ("download.done", "download.blocked", "download.canceled", "download.failed"):
            if self._dl_log_count < self._dl_log_max_per_window:
                self._dl_log_count += 1
                self._log_action(
                    {
                        "event": event_name,
                        "name": str(record.get("name") or ""),
                        "bytes": int(record.get("bytes") or 0),
                        "reason": str(record.get("reason") or ""),
                        "url": str(record.get("url") or ""),
                    }
                )
                self._broadcast("log", self._recent_logs[-1])
                self._broadcast("state", self.public_state())
            else:
                self._dl_log_suppressed += 1
            return
        if self._dl_log_count < self._dl_log_max_per_window and self._dl_log_suppressed == 0:
            self._broadcast("state", self.public_state())

    # ------------------------------------------------------------------ console event bus

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self._event_queues.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._event_queues.discard(q)

    def _broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        ev = {"type": event_type, "data": data, "ts": time.time()}
        for q in list(self._event_queues):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(ev)
                except asyncio.QueueEmpty:
                    pass

    # ------------------------------------------------------------------ user / console actions

    def submit_user_task(self, text: str) -> dict[str, Any]:
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("task text is empty")
        if self.state.stopped:
            raise RuntimeError("STOP is active; press Resume first")
        if self.link is None or not self.link.connected:
            raise RuntimeError("not connected to hub")
        client_id = "c_" + secrets.token_hex(8)
        self._pending_client_ids.add(client_id)
        self.link.send({"t": "user.task", "text": cleaned, "client_id": client_id})
        return {"client_id": client_id, "text": cleaned}

    def send_user_message(self, text: str, task_id: str | None = None) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            raise ValueError("message text is empty")
        if self.link is None or not self.link.connected:
            raise RuntimeError("not connected to hub")
        self.link.send({"t": "user.message", "task": task_id, "text": cleaned})

    async def trigger_stop(self, task_id: str | None = None, *, notify_hub: bool = True) -> None:
        """Latch STOP to disk, cancel running act/approvals/offers/launcher, notify hub.

        With a task id (the Sabha UI's "stop this task") only that task ends here: its grant is dropped and its
        action in flight, approvals and offer are cancelled, but nothing is latched. A person stopping one task
        has not asked to freeze the laptop; the global STOP (task_id None) does that.
        """
        if task_id is not None:
            await self._stop_one_task(task_id)
            if notify_hub and self.link is not None and self.link.connected:
                self.link.send({"t": "user.stop", "task": task_id})
            self._log_action({"event": "stop", "task": task_id, "stopped": False})
            self._broadcast("state", self.public_state())
            return
        self.state.stopped = True
        self.policy.stopped = True
        self._stop_event.set()
        for g in list(self._grants.values()):
            g.stop_event.set()
        self._revoke_exec_download(None)
        self.state.save()

        # Cancel running action immediately (AgentBrowser.act releases pressed buttons/keys).
        act_task = self._current_act_task
        if act_task is not None and not act_task.done():
            act_task.cancel()

        # Cancel all pending approvals & offers immediately.
        for ap in list(self._pending_approvals.values()):
            if not ap.future.done():
                ap.future.set_result("stopped")
        for off in list(self._pending_offers.values()):
            if not off.future.done():
                off.future.set_result((False, "STOP is active"))

        self._grants.clear()

        # Abort launcher if running.
        if self.launcher is not None and hasattr(self.launcher, "abort"):
            try:
                await self.launcher.abort()
            except Exception:
                pass

        if notify_hub and self.link is not None and self.link.connected:
            self.link.send({"t": "user.stop", "task": task_id})
        self.send_status()
        self._log_action({"event": "stop", "task": task_id, "stopped": True})
        self._broadcast("state", self.public_state())

    async def _stop_one_task(self, task_id: str) -> None:
        grant = self._grants.pop(task_id, None)  # first, so nothing new of this task can start
        if grant is not None:
            grant.stop_event.set()
        self._revoke_exec_download(task_id)
        act_task = self._current_act_task
        if act_task is not None and not act_task.done() and self._current_act_task_id == task_id:
            act_task.cancel()
        for ap in list(self._pending_approvals.values()):
            if ap.task_id == task_id and not ap.future.done():
                ap.future.set_result("deny")
        for off in list(self._pending_offers.values()):
            if off.task_id == task_id and not off.future.done():
                off.future.set_result((False, "stopped"))
        if task_id in self._tasks:
            self._tasks[task_id]["state"] = "stopped"

    def resume(self) -> None:
        """Clear STOP latch locally (console Resume or CLI `resume` only)."""
        self.state.stopped = False
        self.policy.stopped = False
        self._stop_event.clear()
        self.state.save()
        self.send_status()
        self._log_action({"event": "resume", "stopped": False})
        self._broadcast("state", self.public_state())

    def decide_approval(self, approval_id: str, decision: str) -> bool:
        if decision not in ("approve", "deny"):
            raise ValueError("decision must be 'approve' or 'deny'")
        ap = self._pending_approvals.get(approval_id)
        if ap is None or ap.future.done():
            return False
        ap.future.set_result(decision)
        return True

    def decide_offer(self, offer_id: str, accept: bool) -> bool:
        off = self._pending_offers.get(offer_id)
        if off is None or off.future.done():
            return False
        if accept and self.state.stopped:
            off.future.set_result((False, "STOP is active"))
            return False
        off.future.set_result((bool(accept), "" if accept else "declined by user"))
        return True

    def update_settings(
        self,
        *,
        accept_ui_tasks: bool | None = None,
        hub_url_override: str | None = None,
        kaggle_notebook_url: str | None = None,
    ) -> dict[str, Any]:
        if accept_ui_tasks is not None:
            self.config.accept_ui_tasks = bool(accept_ui_tasks)
        if hub_url_override is not None:
            cleaned = hub_url_override.strip()
            if self.link is not None:
                if not self.link.set_hub_url_override(cleaned):
                    raise ValueError("hub_url_override must be a bare https:// origin (or empty)")
                self.config.hub_url_override = self.link.hub_url_override
            else:
                self.config.hub_url_override = cleaned
        if kaggle_notebook_url is not None:
            self.config.kaggle_notebook_url = kaggle_notebook_url.strip()
        self.config.save()
        self._broadcast("state", self.public_state())
        return {
            "accept_ui_tasks": self.config.accept_ui_tasks,
            "hub_url_override": self.config.hub_url_override,
            "kaggle_notebook_url": self.config.kaggle_notebook_url,
        }

    def latest_screenshot_bytes(self) -> bytes | None:
        return self._last_screenshot

    # ------------------------------------------------------------------ hub -> hands dispatch (never blocks reader!)

    def _on_hub_frame(self, frame: dict[str, Any]) -> None:
        ftype = str(frame.get("t") or "")
        req_id = frame.get("id")
        if ftype == "task.start":
            self._spawn(self._handle_task_start(frame), name=f"task-start-{req_id}")
        elif ftype == "observe":
            self._spawn(self._handle_observe(frame), name=f"observe-{req_id}")
        elif ftype == "act":
            self._spawn(self._handle_act(frame), name=f"act-{req_id}")
        elif ftype == "task.end":
            self._handle_task_end(frame)
        elif ftype == "stop":
            self._spawn(self._handle_hub_stop(frame), name=f"hub-stop-{req_id}")
        elif ftype == "task.update":
            self._handle_task_update(frame)
        elif ftype == "model":
            st = str(frame.get("state") or "")
            if st in ("ready", "loading", "down"):
                self._hub_model = st
                self._show_model()
                self._broadcast("state", self.public_state())
        elif ftype == "error":
            log.warning("hub error frame: %s", frame.get("error"))
        else:
            if req_id is not None and self.link is not None:
                self.link.send({"t": "error", "re": str(req_id), "error": f"unknown frame type: {ftype}"})

    async def _handle_task_start(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        task_obj = frame.get("task")
        if not isinstance(task_obj, dict):
            self._send_grant(req_id, "", False, "missing task object")
            return
        task_id = str(task_obj.get("id") or "")
        text = str(task_obj.get("text") or "")
        origin = str(task_obj.get("origin") or task_obj.get("source") or "ui")
        client_id = str(task_obj.get("client_id") or "")
        if not task_id:
            self._send_grant(req_id, "", False, "missing task id")
            return

        if self.state.stopped:
            self._send_grant(req_id, task_id, False, "STOP is active")
            return

        # Record task in local mirror (note: recording never grants execution!).
        self._record_task({"id": task_id, "text": text, "origin": origin, "state": "starting"})

        # Console tasks auto-grant ONLY when client_id matches a pending locally-generated client_id.
        granted = False
        grant_origin = "ui"
        reason = ""
        log_reason: str | None = None

        if client_id and client_id in self._pending_client_ids and client_id not in self.state.used_client_ids:
            self._pending_client_ids.discard(client_id)
            self.state.mark_client_id_used(client_id)
            granted = True
            grant_origin = "console"
            reason = "console task"
        elif self.config.accept_ui_tasks:
            # UI task: auto-grant only if laptop setting accept_ui_tasks is True.
            granted = True
            grant_origin = "ui"
            reason = "accept_ui_tasks enabled"
            log_reason = "accept_ui_tasks"
        else:
            # Otherwise wait for local user to Accept or Decline in the console.
            loop = asyncio.get_running_loop()
            offer_id = "of_" + secrets.token_hex(6)
            offer = _PendingOffer(
                id=offer_id,
                req_id=req_id,
                task_id=task_id,
                text=text,
                created=time.time(),
                future=loop.create_future(),
            )
            self._pending_offers[offer_id] = offer
            self._broadcast("offer", offer.public())
            self._broadcast("state", self.public_state())

            try:
                granted, reason = await asyncio.wait_for(offer.future, timeout=self.offer_timeout_s)
            except TimeoutError:
                granted, reason = False, "timed out waiting for laptop acceptance"
            finally:
                self._pending_offers.pop(offer_id, None)
            log_reason = reason

        if granted and self.state.stopped:
            granted, reason = False, "STOP is active"
            log_reason = reason

        if granted:
            try:
                await self._ensure_browser()
            except _BrowserStartError as exc:
                granted, reason = False, str(exc)
                log_reason = reason

        if granted and self.state.stopped:
            granted, reason = False, "STOP is active"
            log_reason = reason

        if granted:
            self._grants[task_id] = _TaskGrant(task_id=task_id, text=text, origin=grant_origin)
            self._record_task({"id": task_id, "text": text, "origin": grant_origin, "state": "running"})
        else:
            self._record_task({"id": task_id, "text": text, "origin": grant_origin, "state": "declined"})

        log_entry: dict[str, Any] = {"event": "task.grant", "task": task_id, "origin": grant_origin, "granted": granted}
        if log_reason is not None:
            log_entry["reason"] = log_reason
        self._log_action(log_entry)
        self._send_grant(req_id, task_id, granted, reason)
        self._broadcast("state", self.public_state())

    def _send_grant(self, req_id: str, task_id: str, granted: bool, reason: str) -> None:
        if self.link is None:
            return
        self.link.send(
            {
                "t": "task.grant",
                "re": req_id,
                "task": task_id,
                "granted": bool(granted),
                "reason": reason,
            }
        )

    def _handle_task_end(self, frame: dict[str, Any]) -> None:
        task_id = str(frame.get("task") or "")
        state = str(frame.get("state") or "done")
        grant = self._grants.pop(task_id, None)
        if grant is not None:
            grant.stop_event.set()
        self._revoke_exec_download(task_id)
        for off in list(self._pending_offers.values()):
            if off.task_id == task_id and not off.future.done():
                off.future.set_result((False, "task ended"))
        for ap in list(self._pending_approvals.values()):
            if ap.task_id == task_id and not ap.future.done():
                ap.future.set_result("deny")
        if task_id in self._tasks:
            self._tasks[task_id]["state"] = state
        else:
            self._record_task({"id": task_id, "state": state})
        self._log_action({"event": "task.end", "task": task_id, "state": state})
        self._broadcast("state", self.public_state())

    def _handle_task_update(self, frame: dict[str, Any]) -> None:
        task_obj = frame.get("task")
        if not isinstance(task_obj, dict) or not task_obj.get("id"):
            return
        # task.update is informational only; it NEVER creates or extends a grant.
        self._record_task(dict(task_obj))
        st = str(task_obj.get("state") or "")
        if st == "running":
            self._task_running = True
        elif st in ("done", "failed", "stopped", "waiting_user"):
            self._task_running = False
        self._show_model()
        self._broadcast("task.update", dict(task_obj))

    def _show_model(self) -> None:
        """The console's model line: the hub's report, or "running" while a task runs on a model that is up."""
        hub = self._hub_model or "unknown"
        self.model_state = "running" if self._task_running and hub in ("ready", "unknown") else hub

    def _record_task(self, task_obj: dict[str, Any]) -> None:
        tid = str(task_obj.get("id") or "")
        if not tid:
            return
        cur = self._tasks.get(tid, {})
        cur.update(task_obj)
        self._tasks[tid] = cur
        self._tasks.move_to_end(tid)
        while len(self._tasks) > MAX_TASKS_KEPT:
            self._tasks.popitem(last=False)

    async def _handle_hub_stop(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        task_id = frame.get("task")
        await self.trigger_stop(task_id=str(task_id) if task_id else None, notify_hub=False)
        if self.link is not None:
            self.link.send({"t": "stop.ack", "re": req_id, "stopped": True})

    async def _handle_observe(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        task_id = str(frame.get("task") or "")
        tab = frame.get("tab")
        shot = bool(frame.get("shot", True))
        max_elems = int(frame.get("max_elems", 150))

        if self.state.stopped:
            self._send_error(req_id, "stopped", status="stopped")
            return
        if task_id not in self._grants:
            self._send_error(req_id, "task not granted")
            return

        restarts_before = self._browser_restarts
        try:
            await self._ensure_browser()
        except _BrowserStartError as exc:
            self._send_error(req_id, str(exc))
            return

        if self.state.stopped:
            self._send_error(req_id, "stopped", status="stopped")
            return
        if task_id not in self._grants:
            self._send_error(req_id, "task not granted")
            return

        if tab is not None and self._browser_restarts != restarts_before:
            tab = None

        try:
            obs = await self.browser.observe(tab=tab, shot=shot, max_elems=max_elems)
        except Exception as exc:
            self._send_error(req_id, f"observe failed: {exc}")
            return

        if self.state.stopped:
            self._send_error(req_id, "stopped", status="stopped")
            return

        grant = self._grants.get(task_id)
        if grant is not None:
            dl_since_fn = getattr(self.browser, "downloads_since", None)
            if callable(dl_since_fn):
                obs["downloads"] = dl_since_fn(grant.granted_at, limit=10)

        obs_id = "o_" + secrets.token_hex(8)
        tab_id = str(obs.get("tab") or tab or "T1")
        self._latest_obs[tab_id] = _LatestObs(
            obs_id=obs_id,
            tab=tab_id,
            url=str(obs.get("url") or ""),
            ts=float(obs.get("ts") or time.time()),
            used=False,
        )

        # Keep latest screenshot in memory for the local console's live view (never logged to disk).
        shot_obj = obs.get("shot")
        if isinstance(shot_obj, dict) and isinstance(shot_obj.get("b64"), str):
            try:
                self._last_screenshot = base64.b64decode(shot_obj["b64"])
                self._last_screenshot_ts = time.time()
            except ValueError:
                pass

        if self.link is not None:
            self.link.send({"t": "obs", "re": req_id, "obs_id": obs_id, **obs})
        self._broadcast("obs", {"tab": tab_id, "url": _sanitize_url(str(obs.get("url") or "")), "ts": self._last_screenshot_ts})

    async def _handle_act(self, frame: dict[str, Any]) -> None:
        req_id = str(frame.get("id") or "")
        task_id = str(frame.get("task") or "")
        obs_id = str(frame.get("obs_id") or "")
        action = frame.get("action")

        # Fast-path idempotency cache hit: never re-execute a repeated request id.
        if req_id and req_id in self._result_cache:
            self._send_result(req_id, self._result_cache[req_id])
            return

        async with self._act_lock:
            # Re-check cache after acquiring lock in case duplicate arrived while running.
            if req_id and req_id in self._result_cache:
                self._send_result(req_id, self._result_cache[req_id])
                return

            result = await self._execute_act_locked(req_id, task_id, obs_id, action)
            if req_id:
                self._cache_result(req_id, result)
            self._send_result(req_id, result)

    async def _wait_action_gap(self, grant: _TaskGrant) -> bool:
        """Enforce at least `min_action_gap_s` from the end of one action to the start of the next.

        Ends immediately on STOP or per-task stop. Uses monotonic deadlines so short Windows
        timer ticks never wake early. Returns True if ready to run, False if stopped.
        """
        if self.state.stopped or grant.task_id not in self._grants or grant.stop_event.is_set():
            return False
        if self.min_action_gap_s <= 0.0 or grant.last_action_ended_at is None:
            return True
        deadline = grant.last_action_ended_at + self.min_action_gap_s
        while True:
            if self.state.stopped or grant.task_id not in self._grants or grant.stop_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return True
            stop_global = asyncio.create_task(self._stop_event.wait())
            stop_task = asyncio.create_task(grant.stop_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {stop_global, stop_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                stop_global.cancel()
                stop_task.cancel()
                raise
            if done:
                return False

    async def _execute_act_locked(
        self,
        req_id: str,
        task_id: str,
        obs_id: str,
        action: Any,
    ) -> dict[str, Any]:
        # 1. STOP latch check.
        if self.state.stopped:
            res = {"status": "stopped", "detail": "STOP is active", "changed": _empty_changed(), "error": "stopped"}
            self._log_action({"event": "act", "req_id": req_id, "task": task_id, "decision": "stopped", "status": "stopped"})
            return res

        # 2. Task grant check.
        grant = self._grants.get(task_id)
        if grant is None:
            res = {"status": "failed", "detail": "task not granted", "changed": _empty_changed(), "error": "task not granted"}
            self._log_action({"event": "act", "req_id": req_id, "task": task_id, "decision": "reject", "status": "failed", "error": "task not granted"})
            return res

        if not isinstance(action, dict) or not action.get("kind"):
            return {"status": "failed", "detail": "invalid action", "changed": _empty_changed(), "error": "invalid action"}

        # 2.5. Ensure managed Chrome is running before checking obs_id or resolving targets.
        # If Chrome died and relaunches here, _latest_obs is cleared so any pre-relaunch obs_id
        # fails step 3 with "stale observation".
        try:
            await self._ensure_browser()
        except _BrowserStartError as exc:
            msg = str(exc)
            res = {"status": "failed", "detail": msg, "changed": _empty_changed(), "error": msg}
            self._log_action(
                {
                    "event": "act",
                    "req_id": req_id,
                    "task": task_id,
                    "action": _sanitize_action(action),
                    "decision": "browser_down",
                    "status": "failed",
                    "error": msg,
                }
            )
            return res

        if self.state.stopped:
            res = {"status": "stopped", "detail": "STOP is active", "changed": _empty_changed(), "error": "stopped"}
            self._log_action({"event": "act", "req_id": req_id, "task": task_id, "decision": "stopped", "status": "stopped"})
            return res
        if task_id not in self._grants:
            res = {"status": "failed", "detail": "task not granted", "changed": _empty_changed(), "error": "task not granted"}
            self._log_action({"event": "act", "req_id": req_id, "task": task_id, "decision": "reject", "status": "failed", "error": "task not granted"})
            return res

        restarts_at_obs = self._browser_restarts

        # 3. Observation freshness & one-act-per-observation check (SKYDIVE.md 3.4).
        kind = str(action.get("kind") or "")
        if kind in ("switch_tab", "close_tab", "new_tab"):
            target_tab = str(getattr(self.browser, "active_tab", None) or "")
        else:
            target_tab = str(action.get("tab") or getattr(self.browser, "active_tab", None) or "")
        latest = self._latest_obs.get(target_tab) if target_tab else None
        if latest is None and not target_tab and len(self._latest_obs) == 1:
            latest = next(iter(self._latest_obs.values()))
        if not obs_id or latest is None or latest.obs_id != obs_id or latest.used:
            res = {
                "status": "failed",
                "detail": "stale observation",
                "changed": _empty_changed(),
                "error": "stale observation",
            }
            self._log_action(
                {
                    "event": "act",
                    "req_id": req_id,
                    "task": task_id,
                    "action": _sanitize_action(action),
                    "decision": "stale_obs",
                    "status": "failed",
                }
            )
            return res

        # Consume this observation atomically so a second act cannot reuse it.
        latest.used = True

        # 4. Resolve target in live browser.
        try:
            resolved = await self.browser.resolve(action)
        except Exception as exc:
            return {
                "status": "failed",
                "detail": f"resolve failed: {exc}",
                "changed": _empty_changed(),
                "error": str(exc),
            }

        # 5. Classify action with policy.
        decision = self.policy.classify(
            action,
            resolved,
            grant.policy_ctx,
            allow_origins=self._allow_origins,
        )

        safe_action = _sanitize_action(action, resolved)
        page_url = _sanitize_url(str(resolved.get("url") or ""))

        if decision.kind == "block":
            status = "stopped" if self.state.stopped else "blocked"
            res = {
                "status": status,
                "detail": decision.reason,
                "changed": _empty_changed(),
                "error": decision.reason,
            }
            self._log_action(
                {
                    "event": "act",
                    "req_id": req_id,
                    "task": task_id,
                    "url": page_url,
                    "action": safe_action,
                    "decision": "block",
                    "reason": decision.reason,
                    "status": status,
                }
            )
            self._broadcast("log", self._recent_logs[-1])
            return res

        # 6. Local approval flow when decision == "ask".
        approved_exec_download = False
        if decision.kind == "ask":
            before_ident = _target_identity(resolved)
            ap_id = "ap_" + secrets.token_hex(6)
            approval_obj = {
                "id": ap_id,
                "task": task_id,
                "action": safe_action,
                "action_hash": protocol.action_hash(action),
                "reason": decision.reason,
                "target": _format_approval_target(action, resolved),
                "url": _sanitize_url(str(resolved.get("url") or action.get("url") or "")),
                "expires": round(time.time() + self.approval_timeout_s, 1),
            }
            loop = asyncio.get_running_loop()
            pending = _PendingApproval(
                id=ap_id,
                req_id=req_id,
                task_id=task_id,
                approval=approval_obj,
                future=loop.create_future(),
            )
            self._pending_approvals[ap_id] = pending
            if self.link is not None:
                self.link.send({"t": "approval.ask", "re": req_id, "approval": approval_obj})
            self._broadcast("approval.ask", approval_obj)
            self._broadcast("state", self.public_state())

            try:
                outcome = await asyncio.wait_for(pending.future, timeout=self.approval_timeout_s)
            except TimeoutError:
                outcome = "expired"
            finally:
                self._pending_approvals.pop(ap_id, None)

            done_decision = "deny" if outcome == "stopped" else outcome
            if self.link is not None:
                self.link.send({"t": "approval.done", "id": ap_id, "decision": done_decision})
            self._broadcast("approval.done", {"id": ap_id, "decision": done_decision})
            self._broadcast("state", self.public_state())

            if outcome == "stopped" or self.state.stopped:
                res = {"status": "stopped", "detail": "STOP is active", "changed": _empty_changed(), "error": "stopped"}
                self._log_action(
                    {
                        "event": "act",
                        "req_id": req_id,
                        "task": task_id,
                        "url": page_url,
                        "action": safe_action,
                        "decision": "ask",
                        "approval": "stopped",
                        "reason": decision.reason,
                        "status": "stopped",
                    }
                )
                return res

            if outcome == "deny":
                res = {
                    "status": "denied",
                    "detail": f"denied by user ({decision.reason})",
                    "changed": _empty_changed(),
                    "error": "denied",
                }
                self._log_action(
                    {
                        "event": "act",
                        "req_id": req_id,
                        "task": task_id,
                        "url": page_url,
                        "action": safe_action,
                        "decision": "ask",
                        "approval": "deny",
                        "reason": decision.reason,
                        "status": "denied",
                    }
                )
                self._broadcast("log", self._recent_logs[-1])
                return res

            if outcome != "approve":
                res = {
                    "status": "denied",
                    "detail": "no answer",
                    "changed": _empty_changed(),
                    "error": "no answer",
                }
                self._log_action(
                    {
                        "event": "act",
                        "req_id": req_id,
                        "task": task_id,
                        "url": page_url,
                        "action": safe_action,
                        "decision": "ask",
                        "approval": "expired",
                        "reason": decision.reason,
                        "status": "denied",
                    }
                )
                self._broadcast("log", self._recent_logs[-1])
                return res

            # Wait for any remaining per-task minimum gap before re-resolving so the re-resolve stays fresh.
            if not await self._wait_action_gap(grant):
                detail = "STOP is active" if self.state.stopped else "stopped"
                res = {"status": "stopped", "detail": detail, "changed": _empty_changed(), "error": "stopped"}
                self._log_action(
                    {
                        "event": "act",
                        "req_id": req_id,
                        "task": task_id,
                        "url": page_url,
                        "action": safe_action,
                        "decision": "stopped",
                        "status": "stopped",
                    }
                )
                return res

            # Re-resolve right before executing the approved action (SKYDIVE.md 5.2).
            try:
                await self._ensure_browser()
            except _BrowserStartError as exc:
                msg = str(exc)
                return {
                    "status": "failed",
                    "detail": msg,
                    "changed": _empty_changed(),
                    "error": msg,
                }
            if self.state.stopped:
                return {"status": "stopped", "detail": "STOP is active", "changed": _empty_changed(), "error": "stopped"}
            if task_id not in self._grants:
                return {"status": "failed", "detail": "task not granted", "changed": _empty_changed(), "error": "task not granted"}
            if self._browser_restarts != restarts_at_obs:
                msg = "the page changed after approval"
                res = {"status": "failed", "detail": msg, "changed": _empty_changed(), "error": msg}
                self._log_action(
                    {
                        "event": "act",
                        "req_id": req_id,
                        "task": task_id,
                        "url": page_url,
                        "action": safe_action,
                        "decision": "ask",
                        "approval": "invalidated_page_changed",
                        "reason": decision.reason,
                        "status": "failed",
                    }
                )
                self._broadcast("log", self._recent_logs[-1])
                return res
            try:
                resolved_after = await self.browser.resolve(action)
            except Exception as exc:
                return {
                    "status": "failed",
                    "detail": f"resolve after approval failed: {exc}",
                    "changed": _empty_changed(),
                    "error": str(exc),
                }
            after_ident = _target_identity(resolved_after)
            if after_ident != before_ident:
                msg = "the page changed after approval"
                res = {"status": "failed", "detail": msg, "changed": _empty_changed(), "error": msg}
                self._log_action(
                    {
                        "event": "act",
                        "req_id": req_id,
                        "task": task_id,
                        "url": _sanitize_url(str(resolved_after.get("url") or "")),
                        "action": safe_action,
                        "decision": "ask",
                        "approval": "invalidated_page_changed",
                        "reason": decision.reason,
                        "status": "failed",
                    }
                )
                self._broadcast("log", self._recent_logs[-1])
                return res

            if decision.reason.startswith("executable download"):
                approved_exec_download = True

        # 7. Execute action in browser (enforcing per-task minimum gap; cancellation-safe for STOP).
        if not await self._wait_action_gap(grant):
            detail = "STOP is active" if self.state.stopped else "stopped"
            res = {"status": "stopped", "detail": detail, "changed": _empty_changed(), "error": "stopped"}
            self._log_action(
                {
                    "event": "act",
                    "req_id": req_id,
                    "task": task_id,
                    "url": page_url,
                    "action": safe_action,
                    "decision": "stopped",
                    "status": "stopped",
                }
            )
            return res

        if self.state.stopped:
            return {"status": "stopped", "detail": "STOP is active", "changed": _empty_changed(), "error": "stopped"}

        try:
            await self._ensure_browser()
        except _BrowserStartError as exc:
            msg = str(exc)
            return {"status": "failed", "detail": msg, "changed": _empty_changed(), "error": msg}
        if self.state.stopped:
            return {"status": "stopped", "detail": "STOP is active", "changed": _empty_changed(), "error": "stopped"}
        if task_id not in self._grants:
            return {"status": "failed", "detail": "task not granted", "changed": _empty_changed(), "error": "task not granted"}
        if self._browser_restarts != restarts_at_obs:
            res = {"status": "failed", "detail": "stale observation", "changed": _empty_changed(), "error": "stale observation"}
            self._log_action(
                {
                    "event": "act",
                    "req_id": req_id,
                    "task": task_id,
                    "action": safe_action,
                    "decision": "stale_obs",
                    "status": "failed",
                }
            )
            return res

        if approved_exec_download:
            allow_fn = getattr(self.browser, "allow_executable_download", None)
            if callable(allow_fn):
                allow_fn(task_id, seconds=30.0)

        act_task = asyncio.create_task(self.browser.act(action), name=f"browser-act-{req_id}")
        self._current_act_task = act_task
        self._current_act_task_id = task_id
        try:
            res = await act_task
        except asyncio.CancelledError:
            # STOP (latched) or "stop this task" (grant dropped) cancelled it: answer, so the hub knows.
            # If the browser restarted mid-action, report failure instead of crashing the worker.
            # Any other cancel (the daemon shutting down) propagates.
            if self.state.stopped or task_id not in self._grants:
                res = {
                    "status": "stopped",
                    "detail": "stopped during execution",
                    "changed": _empty_changed(),
                    "error": "stopped",
                }
            elif self._started and self._current_act_task is not act_task:
                res = {
                    "status": "failed",
                    "detail": "browser restarted during execution",
                    "changed": _empty_changed(),
                    "error": "browser restarted",
                }
            else:
                raise
        except Exception as exc:
            res = {
                "status": "failed",
                "detail": str(exc),
                "changed": _empty_changed(),
                "error": str(exc),
            }
        finally:
            if self._current_act_task is act_task:
                self._current_act_task = None
                self._current_act_task_id = ""
            grant.last_action_ended_at = time.monotonic()

        # Update per-task policy context counters and sensitive-domain visits.
        grant.policy_ctx.record_action(_action_signature(action))
        if res.get("status") == "done":
            kind = str(action.get("kind") or "")
            if kind in ("navigate", "new_tab"):
                nav_url = str(action.get("url") or "")
                sens = self.policy.match_sensitive_domain(nav_url)
                if sens:
                    host = (urlsplit(nav_url).hostname or "").lower()
                    if host:
                        grant.policy_ctx.visited_sensitive_domains.add(host)
                    grant.policy_ctx.visited_sensitive_domains.add(sens)
            elif kind == "click":
                href = str(((resolved or {}).get("target") or {}).get("href") or "")
                sens = self.policy.match_sensitive_domain(href)
                if sens:
                    host = (urlsplit(href).hostname or "").lower()
                    if host:
                        grant.policy_ctx.visited_sensitive_domains.add(host)
                    grant.policy_ctx.visited_sensitive_domains.add(sens)

        # Redact password/sensitive detail in logs too.
        detail_for_log = str(res.get("detail") or "")
        if _is_sensitive_type(action, resolved):
            detail_for_log = "typed <redacted>"

        act_log: dict[str, Any] = {
            "event": "act",
            "req_id": req_id,
            "task": task_id,
            "url": page_url,
            "action": safe_action,
            "decision": decision.kind,
            "reason": decision.reason,
            "status": res.get("status"),
            "detail": detail_for_log,
            "error": res.get("error", ""),
        }
        if "settle_ms" in res:
            act_log["settle_ms"] = res["settle_ms"]
        self._log_action(act_log)
        self._broadcast("log", self._recent_logs[-1])
        return res

    # ------------------------------------------------------------------ wire replies & logging

    def _cache_result(self, req_id: str, result: dict[str, Any]) -> None:
        self._result_cache[req_id] = dict(result)
        self._result_cache.move_to_end(req_id)
        while len(self._result_cache) > RESULT_CACHE_MAX:
            self._result_cache.popitem(last=False)

    def _send_result(self, req_id: str, result: dict[str, Any]) -> None:
        if self.link is None:
            return
        self.link.send(
            {
                "t": "result",
                "re": req_id,
                "status": result.get("status", "failed"),
                "detail": result.get("detail", ""),
                "changed": result.get("changed") or _empty_changed(),
                "error": result.get("error", ""),
            }
        )

    def _send_error(self, req_id: str, error: str, *, status: str | None = None) -> None:
        if self.link is None:
            return
        frame: dict[str, Any] = {"t": "error", "re": req_id, "error": error}
        if status is not None:
            frame["status"] = status
        self.link.send(frame)

    def _log_action(self, record: dict[str, Any]) -> None:
        entry = {"ts": round(time.time(), 3), **record}
        # Guarantee no screenshot blob ever hits disk.
        entry.pop("shot", None)
        entry.pop("b64", None)
        self._recent_logs.append(entry)
        if len(self._recent_logs) > RECENT_LOGS_MAX:
            self._recent_logs = self._recent_logs[-RECENT_LOGS_MAX:]

        log_path: Path = self.config.actions_log_path
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            log.debug("failed to append actions.jsonl at %s", log_path)
