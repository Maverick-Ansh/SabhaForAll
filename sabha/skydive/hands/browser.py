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
import re
import shutil
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlsplit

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
from sabha.skydive.hands.policy import EXECUTABLE_EXTENSIONS, Policy, _executable_ext

try:  # optional: scales window-mode screenshots from device pixels down to CSS pixels
    from PIL import Image as _PILImage
except ImportError:  # pragma: no cover - the screenshot is then sent at device pixels (coordinates still work)
    _PILImage = None


def _fit_jpeg_b64(b64: str, w: int, h: int, quality: int = 70) -> str:
    """Scale a base64 JPEG down to w x h CSS pixels (a 150% display captures 1.5x that).

    The model points in [0, 1000] of the image, so the size only changes how many image tokens the model
    reads, never where a click lands. Returns the input unchanged when it already fits or Pillow is missing.
    """
    if _PILImage is None or w <= 0 or h <= 0:
        return b64
    import base64
    import io

    try:
        with _PILImage.open(io.BytesIO(base64.b64decode(b64))) as img:
            if img.width <= w * 1.05 and img.height <= h * 1.05:
                return b64
            small = img.convert("RGB").resize((int(w), int(h)), _PILImage.BILINEAR)
        out = io.BytesIO()
        small.save(out, format="JPEG", quality=quality)
        return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:  # a screenshot that cannot be scaled is still a screenshot
        return b64

log = logging.getLogger(__name__)

_OBSERVER_JS_PATH = Path(__file__).with_name("observer.js")
OBSERVER_JS = _OBSERVER_JS_PATH.read_text(encoding="utf-8")

SNAP_RADIUS_PX = 12.0
DUPLICATE_CLICK_RADIUS_PX = 2.0
SCREENSHOT_TIMEOUT_S = 3.0
PIXEL_HASH_TIMEOUT_S = 1.5
NAV_LOAD_TIMEOUT_S = 8.0
DEFAULT_SETTLE_QUIET_S = 0.2
DEFAULT_SETTLE_CAP_S = 1.5
SETTLE_POLL_INTERVAL_S = 0.03
SCROLL_MAX_SCREENS = 2.0
WAIT_MAX_S = 10.0

TYPE_CHAR_DELAY_S = 0.012
TYPE_CHUNK_THRESHOLD = 40
CURSOR_MOVE_WAIT_S = 0.08

DOWNLOAD_HISTORY_MAX = 50
DOWNLOAD_MAX_CONCURRENT = 3
DOWNLOAD_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
DOWNLOAD_MAX_NAME_LEN = 150
DEFAULT_DOWNLOAD_MAX_MB = 1024
DOWNLOAD_FILE_WAIT_S = 2.0
DOWNLOAD_DELETE_WAIT_S = 2.0

_ALLOWED_DOWNLOAD_SCHEMES = frozenset({"http", "https", "blob", "data"})
_BIDI_AND_ZW_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
_DOWNLOAD_GUID_FILE_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(\.crdownload)?$"
)
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_BUTTON_MASK = {
    "left": ("left", 1),
    "right": ("right", 2),
    "middle": ("middle", 4),
}


def _split_stem_ext(name: str) -> tuple[str, str]:
    if "." in name and not name.startswith("."):
        stem, suffix = name.rsplit(".", 1)
        if stem and suffix:
            return stem, "." + suffix
    return name, ""


def sanitize_download_name(raw_name: str, *, max_len: int = DOWNLOAD_MAX_NAME_LEN) -> str:
    """Sanitize a suggested download filename for safe storage on Windows/macOS/Linux."""
    stripped = _BIDI_AND_ZW_RE.sub("", str(raw_name or ""))
    base = re.split(r"[/\\]", stripped)[-1]
    cleaned = _INVALID_FILENAME_RE.sub("_", base).strip().rstrip(". ")
    if not cleaned:
        return "download"

    stem, ext = _split_stem_ext(cleaned)
    first_part = cleaned.split(".", 1)[0].rstrip(". ").upper()
    if first_part in _WIN_RESERVED_NAMES or stem.rstrip(". ").upper() in _WIN_RESERVED_NAMES:
        cleaned = "_" + cleaned
        stem, ext = _split_stem_ext(cleaned)

    if len(cleaned) > max_len:
        if ext and len(ext) < max_len:
            keep = max_len - len(ext)
            trimmed = stem[:keep].rstrip(". ")
            if not trimmed:
                trimmed = "download"[:keep]
            cleaned = trimmed + ext
        else:
            cleaned = cleaned[:max_len].rstrip(". ")

    if not cleaned:
        return "download"

    first_part = cleaned.split(".", 1)[0].rstrip(". ").upper()
    if first_part in _WIN_RESERVED_NAMES:
        cleaned = ("_" + cleaned)[:max_len].rstrip(". ")
    return cleaned or "download"


def _short_download_url(url: str, *, max_len: int = 200) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low.startswith("data:"):
        return raw.split(",", 1)[0][:max_len]
    if low.startswith("blob:"):
        return raw.split("?", 1)[0].split("#", 1)[0][:max_len]
    try:
        parts = urlsplit(raw)
        scheme = (parts.scheme or "").lower()
        host = parts.hostname or ""
        if scheme and host:
            netloc = f"[{host}]" if ":" in host else host
            if parts.port:
                netloc = f"{netloc}:{parts.port}"
            return f"{scheme}://{netloc}{parts.path}"[:max_len]
    except ValueError:
        pass
    return raw.split("?", 1)[0].split("#", 1)[0][:max_len]


def _match_executable_suffix(name: str) -> str | None:
    stripped = _BIDI_AND_ZW_RE.sub("", str(name or ""))
    base = re.split(r"[/\\]", stripped)[-1].strip().rstrip(". ").lower()
    if base:
        for ext in EXECUTABLE_EXTENSIONS:
            if base.endswith(ext):
                return ext
    return None


def _download_executable_ext(suggested_name: str, url: str, sanitized_name: str = "") -> str | None:
    for cand in (suggested_name, sanitized_name):
        hit = _match_executable_suffix(cand)
        if hit:
            return hit
    return _executable_ext(url)


def _is_sensitive_type_target(target: dict[str, Any] | None) -> bool:
    if not isinstance(target, dict):
        return False
    if target.get("is_password") or str(target.get("type") or "").lower() == "password":
        return True
    ac_raw = str(target.get("autocomplete") or "").strip().lower()
    if ac_raw:
        for tok in ac_raw.split():
            if tok.startswith("cc-") or tok in ("one-time-code", "current-password", "new-password"):
                return True
    return False


def _rename_download_no_overwrite(src: Path, downloads_dir: Path, desired_name: str) -> Path:
    """Rename `src` to a unique filename in `downloads_dir` without ever overwriting an existing file."""
    stem, ext = _split_stem_ext(desired_name)
    for n in range(0, 10000):
        if n == 0:
            cand_name = desired_name
        else:
            tag = f" ({n})"
            max_stem = max(1, DOWNLOAD_MAX_NAME_LEN - len(ext) - len(tag))
            cand_stem = stem[:max_stem].rstrip(". ") or "download"
            cand_name = f"{cand_stem}{tag}{ext}"
        dest = downloads_dir / cand_name
        if dest == src:
            return dest
        if dest.exists():
            continue
        try:
            if sys.platform == "win32":
                os.rename(src, dest)
            else:
                os.link(src, dest)
                os.unlink(src)
            return dest
        except FileExistsError:
            continue
    raise OSError("could not allocate a unique filename for download")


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
    main_frame_id: str = ""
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
    last_pixel_hash: str | None = None
    viewport: tuple[int, int] | None = None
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
        show_actions: bool = True,
        download_max_mb: int | float = DEFAULT_DOWNLOAD_MAX_MB,
        on_download_event: Callable[[str, dict[str, Any]], None] | None = None,
        settle_quiet_s: float = DEFAULT_SETTLE_QUIET_S,
        settle_cap_s: float = DEFAULT_SETTLE_CAP_S,
    ) -> None:
        if not profile_dir:
            raise ValueError("profile_dir is required so the user's own Chrome profile is never touched")
        if mode not in ("window", "headless"):
            raise ValueError(f"mode must be 'window' or 'headless', got {mode!r}")

        self.chrome_path = chrome_path
        self.profile_dir = Path(profile_dir).expanduser().resolve()
        self.mode = mode
        self.viewport = (int(viewport[0]), int(viewport[1]))
        self.show_actions = bool(show_actions)
        self.download_max_mb = float(download_max_mb)
        self.settle_quiet_s = max(0.0, float(settle_quiet_s))
        self.settle_cap_s = max(0.0, float(settle_cap_s))
        self._on_download_event = on_download_event
        self._type_char_delay_s = TYPE_CHAR_DELAY_S
        self._cursor_move_wait_s = CURSOR_MOVE_WAIT_S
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
        self._frame_to_tab: dict[str, str] = {}
        self._subframe_ids: set[str] = set()
        self._active_tab: str | None = None
        self._next_tab_num = 1
        self._browser_unsubs: list[Callable[[], None]] = []
        self._target_sessions: dict[str, CDPSession] = {}
        self._session_ready: dict[str, asyncio.Event] = {}
        self._guarded_sessions: set[str] = set()
        self._session_unsubs: dict[str, list[Callable[[], None]]] = {}
        self._blocked_requests: list[tuple[str, str]] = []
        self._downloads: list[dict[str, Any]] = []
        self._active_downloads: dict[str, dict[str, Any]] = {}
        self._downloads_by_guid: dict[str, dict[str, Any]] = {}
        self._download_seq: int = 0
        self._download_file_wait_s: float = DOWNLOAD_FILE_WAIT_S
        self._download_delete_wait_s: float = DOWNLOAD_DELETE_WAIT_S
        self._browser_generation: int = 0
        self._exec_download_token: tuple[str, float] | None = None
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

    def _check_url(self, url: str, *, is_main_frame: bool = True) -> tuple[bool, str]:
        return self._policy.url_allowed(
            url,
            allow_origins=self._allow_origins,
            is_main_frame=is_main_frame,
        )

    @property
    def is_running(self) -> bool:
        return self._started and self._cdp is not None and self._cdp.connected

    def lifecycle_info(self) -> dict[str, Any]:
        """Return Chrome process & CDP connection state for lifecycle tracing."""
        cdp_connected = bool(self._cdp is not None and self._cdp.connected)
        chrome = self._chrome
        if chrome is None:
            return {
                "pid": None,
                "reused": False,
                "exit_code": None,
                "process_alive": None,
                "cdp_connected": cdp_connected,
            }
        if chrome.reused or chrome._proc is None:
            return {
                "pid": chrome.pid,
                "reused": bool(chrome.reused),
                "exit_code": None,
                "process_alive": None,
                "cdp_connected": cdp_connected,
            }
        code = chrome.exit_code()
        return {
            "pid": chrome.pid,
            "reused": False,
            "exit_code": code,
            "process_alive": code is None,
            "cdp_connected": cdp_connected,
        }

    @property
    def _animate_actions(self) -> bool:
        return self.mode == "window" and self.show_actions

    def allow_executable_download(self, task_id: str | None = None, seconds: float = 30.0) -> None:
        """Grant a single-use, task-scoped approval token valid on any agent tab."""
        ttl = max(0.0, float(seconds))
        if ttl <= 0.0:
            self._exec_download_token = None
            return
        self._exec_download_token = (str(task_id or ""), time.monotonic() + ttl)

    def revoke_executable_download(self, task_id: str | None = None) -> None:
        """Synchronously revoke the active executable-download token (all if task_id is None)."""
        if task_id is None:
            self._exec_download_token = None
            return
        if self._exec_download_token is not None and self._exec_download_token[0] == str(task_id):
            self._exec_download_token = None

    def _has_valid_exec_download_token(self, tab_id: str | None) -> bool:
        if not tab_id or tab_id not in self._tabs:
            return False
        tok = self._exec_download_token
        if tok is None:
            return False
        _tid, deadline = tok
        if time.monotonic() <= deadline:
            return True
        self._exec_download_token = None
        return False

    def _consume_exec_download_token(self, tab_id: str | None) -> bool:
        if not self._has_valid_exec_download_token(tab_id):
            return False
        self._exec_download_token = None
        return True

    def _lookup_download(self, guid: str) -> dict[str, Any] | None:
        return self._active_downloads.get(guid) or self._downloads_by_guid.get(guid)

    def _cleanup_orphan_downloads(self) -> None:
        """Remove leftover Chrome GUID / .crdownload files not owned by an active download."""
        if not self.downloads_dir.is_dir():
            return
        active_lower = {g.lower() for g in self._active_downloads}
        try:
            entries = list(self.downloads_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
                name = entry.name
                if not _DOWNLOAD_GUID_FILE_RE.match(name):
                    continue
                base_guid = name[:-11] if name.lower().endswith(".crdownload") else name
                if base_guid.lower() in active_lower:
                    continue
                entry.unlink(missing_ok=True)
            except OSError:
                log.debug("could not remove orphan download file %s", entry)

    async def _delete_file_with_retry(self, path: Path, *, timeout: float | None = None) -> None:
        wait_s = self._download_delete_wait_s if timeout is None else float(timeout)
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            try:
                path.unlink(missing_ok=True)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    log.debug("could not delete download artifact %s", path)
                    return
                await asyncio.sleep(0.1)

    async def _delete_download_files(self, guid: str) -> None:
        if not guid:
            return
        await self._delete_file_with_retry(self.downloads_dir / guid)
        await self._delete_file_with_retry(self.downloads_dir / f"{guid}.crdownload")

    def _fail_active_downloads_on_close(self) -> None:
        if not self._active_downloads:
            return
        active = list(self._active_downloads.values())
        self._active_downloads.clear()
        for rec in active:
            rec["state"] = "failed"
            rec["reason"] = "the agent Chrome closed during the download"
            self._emit_download_event("download.failed", rec)

    def downloads_since(self, since_ts: float = 0.0, *, limit: int = 10) -> list[dict[str, Any]]:
        """Last `limit` download records since `since_ts`, shaped for observations."""
        matched = [r for r in self._downloads if r["ts"] >= since_ts]
        return [
            {
                "name": r["name"],
                "bytes": r["bytes"],
                "total": r["total"],
                "state": r["state"],
                "reason": r["reason"],
            }
            for r in matched[-limit:]
        ]

    def recent_downloads(self, limit: int = DOWNLOAD_HISTORY_MAX) -> list[dict[str, Any]]:
        """Recent download records for the local console."""
        return [
            {
                "guid": r["guid"],
                "name": r["name"],
                "url": r["url"],
                "bytes": r["bytes"],
                "total": r["total"],
                "state": r["state"],
                "reason": r["reason"],
                "ts": r["ts"],
                "tab": r["tab"],
            }
            for r in self._downloads[-limit:]
        ]

    def _downloads_free_bytes(self) -> int:
        try:
            self.downloads_dir.mkdir(parents=True, exist_ok=True)
            return int(shutil.disk_usage(self.downloads_dir).free)
        except OSError:
            return 0

    def _emit_download_event(self, event_name: str, rec: dict[str, Any]) -> None:
        cb = self._on_download_event
        if cb is None:
            return
        try:
            cb(
                event_name,
                {
                    "guid": rec["guid"],
                    "name": rec["name"],
                    "url": rec["url"],
                    "bytes": rec["bytes"],
                    "total": rec["total"],
                    "state": rec["state"],
                    "reason": rec["reason"],
                    "ts": rec["ts"],
                    "tab": rec["tab"],
                },
            )
        except Exception:
            log.debug("on_download_event callback failed", exc_info=True)

    def _cancel_download_bg(self, guid: str) -> None:
        if not guid:
            return

        async def _cancel() -> None:
            if self._cdp is not None:
                try:
                    await self._cdp.send("Browser.cancelDownload", {"guid": guid}, timeout=5.0)
                except CDPError:
                    pass
            await self._delete_download_files(guid)

        self._suppress_task(asyncio.create_task(_cancel()))

    def _on_download_will_begin(
        self,
        params: dict[str, Any],
        *,
        generation: int | None = None,
    ) -> None:
        if generation is not None and generation != self._browser_generation:
            return
        guid = str(params.get("guid") or "")
        if not guid:
            return
        url = str(params.get("url") or "")
        suggested = str(params.get("suggestedFilename") or "")
        frame_id = str(params.get("frameId") or "")
        tab_id = self._target_to_tab.get(frame_id) or self._frame_to_tab.get(frame_id)

        raw_name = suggested
        if not raw_name and url:
            try:
                path_part = urlsplit(url.strip()).path or ""
                if path_part and not path_part.endswith("/"):
                    raw_name = path_part.rsplit("/", 1)[-1]
            except ValueError:
                pass
        safe_name = sanitize_download_name(raw_name)
        short_url = _short_download_url(url)
        try:
            init_total = max(0, int(params.get("totalBytes") or 0))
        except (TypeError, ValueError):
            init_total = 0

        active_count = len(self._active_downloads)

        self._download_seq += 1
        rec: dict[str, Any] = {
            "seq": self._download_seq,
            "guid": guid,
            "name": safe_name,
            "url": short_url,
            "bytes": 0,
            "total": init_total,
            "state": "in progress",
            "reason": "",
            "ts": time.time(),
            "tab": tab_id,
        }
        self._downloads.append(rec)
        self._downloads_by_guid[guid] = rec
        if len(self._downloads) > DOWNLOAD_HISTORY_MAX:
            dropped = self._downloads[:-DOWNLOAD_HISTORY_MAX]
            self._downloads = self._downloads[-DOWNLOAD_HISTORY_MAX:]
            for old in dropped:
                self._downloads_by_guid.pop(old["guid"], None)

        block_reason = ""
        try:
            scheme = (urlsplit(url.strip()).scheme or "").lower()
        except ValueError:
            scheme = ""

        if scheme not in _ALLOWED_DOWNLOAD_SCHEMES:
            block_reason = f"blocked download scheme: {scheme or 'missing'}"
        elif scheme in ("http", "https"):
            ok, reason = self._check_url(url)
            if not ok:
                block_reason = reason
        elif scheme == "blob":
            inner = url.strip()[5:]
            if inner.lower().startswith(("http://", "https://")):
                ok, reason = self._check_url(inner)
                if not ok:
                    block_reason = reason

        exec_ext = _download_executable_ext(suggested, url, safe_name)
        if not block_reason and exec_ext:
            if not self._has_valid_exec_download_token(tab_id):
                block_reason = "executable download needs the user's approval"

        if not block_reason:
            max_bytes = int(self.download_max_mb * 1024 * 1024)
            if max_bytes > 0 and init_total > max_bytes:
                block_reason = f"exceeds size limit ({self.download_max_mb:g} MB)"

        if not block_reason and self._downloads_free_bytes() < DOWNLOAD_MIN_FREE_BYTES:
            block_reason = "less than 2 GiB free on downloads drive"

        if not block_reason and active_count >= DOWNLOAD_MAX_CONCURRENT:
            block_reason = f"too many downloads in progress (max {DOWNLOAD_MAX_CONCURRENT})"

        if block_reason:
            rec["state"] = "blocked"
            rec["reason"] = block_reason
            log.warning("Skydive blocked download %r (%s): %s", safe_name, short_url, block_reason)
            self._cancel_download_bg(guid)
            self._emit_download_event("download.blocked", rec)
        else:
            if exec_ext:
                self._consume_exec_download_token(tab_id)
            self._active_downloads[guid] = rec
            self._emit_download_event("download.started", rec)

    def _on_download_progress(
        self,
        params: dict[str, Any],
        *,
        generation: int | None = None,
    ) -> None:
        if generation is not None and generation != self._browser_generation:
            return
        guid = str(params.get("guid") or "")
        if not guid:
            return
        rec = self._lookup_download(guid)
        if rec is None:
            return
        state = str(params.get("state") or "")
        if rec["state"] in ("blocked", "canceled"):
            if state in ("completed", "canceled"):
                self._suppress_task(asyncio.create_task(self._delete_download_files(guid)))
            return
        if rec["state"] in ("done", "failed") or rec.get("_finalizing"):
            return

        try:
            received = max(0, int(params.get("receivedBytes") or 0))
        except (TypeError, ValueError):
            received = rec["bytes"]
        try:
            total = max(0, int(params.get("totalBytes") or 0))
        except (TypeError, ValueError):
            total = rec["total"]

        rec["bytes"] = received
        if total > 0:
            rec["total"] = total

        max_bytes = int(self.download_max_mb * 1024 * 1024)
        if max_bytes > 0 and (rec["bytes"] > max_bytes or rec["total"] > max_bytes):
            self._active_downloads.pop(guid, None)
            rec["state"] = "blocked"
            rec["reason"] = f"exceeds size limit ({self.download_max_mb:g} MB)"
            log.warning("Skydive canceled oversized download %r (%d bytes)", rec["name"], max(rec["bytes"], rec["total"]))
            self._cancel_download_bg(guid)
            self._emit_download_event("download.blocked", rec)
            return

        if state == "completed":
            rec["_finalizing"] = True
            cur_gen = self._browser_generation if generation is None else generation
            self._suppress_task(asyncio.create_task(self._finalize_download(rec, cur_gen)))
        elif state == "canceled":
            self._active_downloads.pop(guid, None)
            rec["state"] = "canceled"
            self._suppress_task(asyncio.create_task(self._delete_download_files(guid)))
            self._emit_download_event("download.canceled", rec)

    async def _finalize_download(self, rec: dict[str, Any], generation: int) -> None:
        guid = rec["guid"]
        guid_path = self.downloads_dir / guid
        deadline = time.monotonic() + max(0.0, self._download_file_wait_s)
        while not guid_path.is_file():
            if generation != self._browser_generation or rec["state"] != "in progress":
                return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)

        if generation != self._browser_generation or rec["state"] != "in progress":
            return

        if not guid_path.is_file():
            self._active_downloads.pop(guid, None)
            rec["state"] = "failed"
            rec["reason"] = "downloaded file did not appear on disk"
            self._emit_download_event("download.failed", rec)
            return

        try:
            real_size = int(guid_path.stat().st_size)
        except OSError as exc:
            self._active_downloads.pop(guid, None)
            rec["state"] = "failed"
            rec["reason"] = f"could not stat downloaded file: {exc}"
            self._emit_download_event("download.failed", rec)
            return

        rec["bytes"] = real_size
        if rec["total"] < real_size:
            rec["total"] = real_size

        max_bytes = int(self.download_max_mb * 1024 * 1024)
        if max_bytes > 0 and real_size > max_bytes:
            self._active_downloads.pop(guid, None)
            rec["state"] = "blocked"
            rec["reason"] = f"exceeds size limit ({self.download_max_mb:g} MB)"
            log.warning("Skydive deleted oversized completed download %r (%d bytes)", rec["name"], real_size)
            await self._delete_download_files(guid)
            self._emit_download_event("download.blocked", rec)
            return

        rename_deadline = time.monotonic() + max(0.0, self._download_delete_wait_s)
        final_path: Path | None = None
        last_exc: OSError | None = None
        while True:
            try:
                final_path = _rename_download_no_overwrite(guid_path, self.downloads_dir, rec["name"])
                break
            except PermissionError as exc:
                last_exc = exc
                if generation != self._browser_generation or rec["state"] != "in progress":
                    return
                if time.monotonic() >= rename_deadline:
                    break
                await asyncio.sleep(0.1)
            except OSError as exc:
                last_exc = exc
                break

        if generation != self._browser_generation or rec["state"] != "in progress":
            return

        if final_path is None:
            self._active_downloads.pop(guid, None)
            rec["state"] = "failed"
            rec["reason"] = f"rename failed: {last_exc}"
            self._emit_download_event("download.failed", rec)
            return

        rec["name"] = final_path.name
        if rec["total"] == 0 and real_size > 0:
            rec["total"] = real_size
        self._active_downloads.pop(guid, None)
        rec["state"] = "done"
        if rec not in self._downloads:
            self._downloads.append(rec)
            self._downloads_by_guid[guid] = rec
            if len(self._downloads) > DOWNLOAD_HISTORY_MAX:
                dropped = self._downloads[:-DOWNLOAD_HISTORY_MAX]
                self._downloads = self._downloads[-DOWNLOAD_HISTORY_MAX:]
                for old in dropped:
                    self._downloads_by_guid.pop(old["guid"], None)
        self._emit_download_event("download.done", rec)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Launch (or reuse) the agent Chrome, connect CDP, install Fetch guard, and adopt the initial tab."""
        if self._started:
            return
        self._fail_active_downloads_on_close()
        self._browser_generation += 1
        gen = self._browser_generation
        self._exec_download_token = None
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

            # Allow downloads into the dedicated downloads folder under GUID names (SKYDIVE.md 5.1).
            self.downloads_dir.mkdir(parents=True, exist_ok=True)
            self._cleanup_orphan_downloads()
            self._browser_unsubs.append(
                self._cdp.on("Browser.downloadWillBegin", lambda p, g=gen: self._on_download_will_begin(p, generation=g))
            )
            self._browser_unsubs.append(
                self._cdp.on("Browser.downloadProgress", lambda p, g=gen: self._on_download_progress(p, generation=g))
            )
            await self._cdp.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allowAndName",
                    "downloadPath": str(self.downloads_dir),
                    "eventsEnabled": True,
                },
            )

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
            if self.mode == "window":
                await self._maximize_window(target_id)
            self._started = True
        except BaseException:
            await self.close()
            raise

    async def _maximize_window(self, target_id: str) -> None:
        """Maximize the agent window once at start.

        --start-maximized is ignored when the profile has a saved window placement, which can leave
        the window under the taskbar. The viewport follows the window in window mode, so this only
        changes what the user sees and how much of the page fits.
        """
        if self._cdp is None:
            return
        try:
            win = await self._cdp.send("Browser.getWindowForTarget", {"targetId": target_id}, timeout=5.0)
            window_id = win.get("windowId") if isinstance(win, dict) else None
            if window_id is None:
                return
            await self._cdp.send(
                "Browser.setWindowBounds",
                {"windowId": window_id, "bounds": {"windowState": "maximized"}},
                timeout=5.0,
            )
        except Exception as exc:  # cosmetic: never fail the start over it
            log.debug("could not maximize the agent window: %s", exc)

    async def close(self) -> None:
        """Close CDP and terminate only the Chrome process tree started by this instance."""
        self._started = False
        self._browser_generation += 1
        self._exec_download_token = None
        self._fail_active_downloads_on_close()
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
        self._frame_to_tab.clear()
        self._subframe_ids.clear()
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
        is_iframe_target = target_type == "iframe"
        guarded = not documents  # workers and the like load no documents: nothing to guard
        cancelled = False
        try:
            if documents:
                await self._install_fetch_guard(session, target_id, is_iframe_target=is_iframe_target)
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

    async def _install_fetch_guard(
        self,
        session: CDPSession,
        target_id: str,
        *,
        is_iframe_target: bool = False,
    ) -> None:
        """Install CDP Fetch Document request interception on `session` (idempotent)."""
        sid = session.session_id
        if sid in self._guarded_sessions:
            return
        unsub = session.on(
            "Fetch.requestPaused",
            lambda p: self._on_fetch_request_paused(
                session,
                target_id,
                p,
                is_iframe_target=is_iframe_target,
            ),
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

    def _is_main_frame_fetch(
        self,
        target_id: str,
        params: dict[str, Any],
        *,
        is_iframe_target: bool = False,
    ) -> bool:
        """Distinguish top-level main-frame Document fetches from subframe documents."""
        if is_iframe_target:
            return False
        frame_id = str(params.get("frameId") or "")
        if not frame_id:
            # Fail closed on a page target when Chrome omits frameId.
            return True
        if frame_id in self._subframe_ids:
            return False
        tab_id = self._target_to_tab.get(target_id)
        tab = self._tabs.get(tab_id) if tab_id else None
        main_fid = tab.main_frame_id if tab is not None and tab.main_frame_id else target_id
        return frame_id == main_fid or frame_id == target_id

    async def _on_fetch_request_paused(
        self,
        session: CDPSession,
        target_id: str,
        params: dict[str, Any],
        *,
        is_iframe_target: bool = False,
    ) -> None:
        request_id = str(params.get("requestId") or "")
        req = params.get("request") or {}
        url = str(req.get("url") or "")
        if not request_id:
            return

        is_main_frame = self._is_main_frame_fetch(target_id, params, is_iframe_target=is_iframe_target)
        ok, reason = self._check_url(url, is_main_frame=is_main_frame)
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
        tab = _TabState(id=tab_id, target_id=target_id, main_frame_id=target_id, url=url, title=title)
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

        await session.send("Page.enable", timeout=10.0)
        await session.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=10.0)
        await session.send("Runtime.enable", timeout=10.0)
        if self.mode == "window":
            # No emulation in a visible window: the page uses the window's real size and the display's real
            # scale. Forcing deviceScaleFactor 1 on a 150% display drew the page at 1x into the top-left corner
            # of the window (the rest white) and real mouse input missed its targets. Screenshots then come at
            # device pixels and are scaled down to CSS size in _capture_screenshot.
            await session.send("Emulation.clearDeviceMetricsOverride", timeout=10.0)
        else:
            vw, vh = self.viewport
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
        for fid in [k for k, v in self._frame_to_tab.items() if v == tab_id]:
            del self._frame_to_tab[fid]
            self._subframe_ids.discard(fid)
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
        if params.get("frameId") in (tab.target_id, tab.main_frame_id):
            tab.nav_started_event.set()
            tab.load_event.clear()

    def _on_frame_navigated(self, tab: _TabState, params: dict[str, Any]) -> None:
        frame = params.get("frame") or {}
        frame_id = str(frame.get("id") or "")
        if frame_id:
            self._frame_to_tab[frame_id] = tab.id
        if frame.get("parentId"):
            if frame_id:
                self._subframe_ids.add(frame_id)
        else:
            if frame_id:
                tab.main_frame_id = frame_id
                self._subframe_ids.discard(frame_id)
            url = str(frame.get("url") or "")
            if url:
                tab.url = url
            tab.last_obs = None
            tab.last_pixel_hash = None
            tab.last_click_point = None
            tab.navigated_event.set()

    def _on_navigated_within_doc(self, tab: _TabState, params: dict[str, Any]) -> None:
        if params.get("frameId") in (tab.target_id, tab.main_frame_id):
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
        vw, vh = self._tab_viewport(t)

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
            measured: tuple[int, int] | None = None
            got_meta = False
            if isinstance(dom_obs, dict):
                elements = dom_obs.get("elements") or []
                if isinstance(dom_obs.get("viewport"), dict):
                    viewport = dict(dom_obs["viewport"])
                    dw = int(round(float(viewport.get("w") or 0)))
                    dh = int(round(float(viewport.get("h") or 0)))
                    if dw > 0 and dh > 0:
                        measured = (dw, dh)
                frames = dom_obs.get("frames") or frames
                if "url" in dom_obs and "title" in dom_obs:
                    got_meta = True
                    if dom_obs.get("url"):
                        t.url = str(dom_obs["url"])
                    t.title = str(dom_obs.get("title") or "")
            # Fall back to a separate eval only if the observer didn't return url/title (older mocks).
            if not got_meta:
                meta = await self._eval_json(
                    t,
                    "({url: String(location.href || ''), title: String(document.title || ''), "
                    "w: Math.round(Number(window.innerWidth) || 0), h: Math.round(Number(window.innerHeight) || 0)})",
                    timeout=5.0,
                )
                if isinstance(meta, dict):
                    if meta.get("url"):
                        t.url = str(meta["url"])
                    t.title = str(meta.get("title") or "")
                    mw = int(round(float(meta.get("w") or 0)))
                    mh = int(round(float(meta.get("h") or 0)))
                    if mw > 0 and mh > 0:
                        measured = (mw, mh)
            for entry in tabs_list:
                if entry["id"] == t.id:
                    entry["url"] = t.url
                    entry["title"] = t.title
            if measured is not None:
                t.viewport = measured
                viewport["w"], viewport["h"] = measured

        shot_obj: dict[str, Any] | None = None
        shot_error: str | None = None
        if shot:
            shot_obj, shot_error = await self._capture_screenshot(t, timeout=SCREENSHOT_TIMEOUT_S)
        else:
            t.last_pixel_hash = None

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
            "downloads": self.downloads_since(0.0, limit=10),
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
        dl_seq_before = self._download_seq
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
            if tab.dialog is None and tab.nav_started_event.is_set() and not tab.load_event.is_set():
                await self._wait_load_or_dialog(tab, timeout=NAV_LOAD_TIMEOUT_S)

        settle_ms = 0
        if kind != "wait":
            settle_ms = await self._wait_for_settle(tab)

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
        started_dls = [r for r in self._downloads if r["seq"] > dl_seq_before]
        for dl in started_dls:
            if dl["state"] == "blocked":
                detail += f"; download blocked: {dl['name']} ({dl['reason']})"
            else:
                detail += f"; download started: {dl['name']}"
        return {
            "status": "done",
            "detail": detail,
            "changed": changed,
            "settle_ms": settle_ms,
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
        stale_err = await self._check_stale_viewport(tab)
        if stale_err is not None:
            return 0.0, 0.0, None, stale_err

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

    def _approx_target_point(self, tab: _TabState, action: dict[str, Any]) -> tuple[float, float] | None:
        """Approximate pointer destination from last_obs or raw x/y for pre-validation cursor glide."""
        if action.get("id") is not None:
            elem_id = int(action["id"])
            obs_elems = (tab.last_obs or {}).get("elements") or []
            expected = next((e for e in obs_elems if e.get("id") == elem_id), None)
            if isinstance(expected, dict):
                box = expected.get("box")
                if isinstance(box, list) and len(box) == 4 and box[2] > 0 and box[3] > 0:
                    return float(box[0] + box[2] / 2.0), float(box[1] + box[3] / 2.0)
            return None
        if action.get("x") is not None and action.get("y") is not None:
            return float(action["x"]), float(action["y"])
        return None

    async def _do_click(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        button = str(action.get("button") or "left").lower()
        if button not in _BUTTON_MASK:
            return "failed", "", f"unsupported mouse button: {button!r}"
        clicks = int(action.get("clicks") or 1)
        if clicks not in (1, 2, 3):
            return "failed", "", f"invalid clicks count: {clicks!r}"

        approx = self._approx_target_point(tab, action)
        if approx is not None:
            await self._cursor_move(tab, approx[0], approx[1], "click")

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
        if tab.dialog is None:
            await self._cursor_click(tab, tx, ty)

        desc = _format_target(target, action.get("element"))
        detail = f"clicked {desc} at ({round(tx)},{round(ty)})"
        return "done", detail, ""

    async def _do_hover(self, tab: _TabState, action: dict[str, Any]) -> tuple[str, str, str]:
        assert tab.session is not None
        approx = self._approx_target_point(tab, action)
        if approx is not None:
            await self._cursor_move(tab, approx[0], approx[1], "hover")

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
            approx = self._approx_target_point(tab, action)
            if approx is not None:
                await self._cursor_move(tab, approx[0], approx[1], "typing")
            tx, ty, target, err = await self._resolve_pointer_target(tab, action)
            if err is not None:
                return "failed", err, err
            focused = await self._call_observer(tab, f"focus({target_id})", timeout=5.0)
            if not focused:
                await self._dispatch_click(tab, tx, ty)
            if tab.dialog is None:
                await self._cursor_click(tab, tx, ty)
        elif action.get("x") is not None and action.get("y") is not None:
            approx = self._approx_target_point(tab, action)
            if approx is not None:
                await self._cursor_move(tab, approx[0], approx[1], "typing")
            tx, ty, target, err = await self._resolve_pointer_target(tab, action)
            if err is not None:
                return "failed", err, err
            await self._dispatch_click(tab, tx, ty)
            if tab.dialog is None:
                await self._cursor_click(tab, tx, ty)
            if isinstance(target, dict) and target.get("id") is not None:
                target_id = int(target["id"])
        else:
            active = await self._call_observer(tab, "activeElement()", timeout=5.0)
            if isinstance(active, dict):
                target = active
                if active.get("id") is not None:
                    target_id = int(active["id"])
                box = active.get("box")
                if isinstance(box, list) and len(box) == 4 and box[2] > 0 and box[3] > 0:
                    await self._cursor_move(tab, box[0] + box[2] / 2.0, box[1] + box[3] / 2.0, "typing", wait=False)

        is_sensitive = _is_sensitive_type_target(target)
        is_password = bool(isinstance(target, dict) and (target.get("is_password") or str(target.get("type") or "").lower() == "password"))
        if not is_sensitive and isinstance(target, dict) and target.get("tag") == "label":
            active_now = await self._call_observer(tab, "activeElement()", timeout=5.0)
            if isinstance(active_now, dict):
                if _is_sensitive_type_target(active_now):
                    is_sensitive = True
                if active_now.get("is_password") or str(active_now.get("type") or "").lower() == "password":
                    is_password = True

        if clear:
            await self._dispatch_key_combo(tab, "Control+A")
            await self._dispatch_key_combo(tab, "Delete")

        if text:
            if self._animate_actions and not is_sensitive:
                marked = await self._call_observer(tab, "markTypingTarget()", timeout=5.0)
                if not marked:
                    msg = f"focus moved while typing; typed 0 of {len(text)} characters"
                    return "failed", msg, msg
                abort_err = await self._type_visible(tab, text)
                if abort_err is not None:
                    return "failed", abort_err, abort_err
            else:
                await tab.session.send("Input.insertText", {"text": text}, timeout=5.0)

        # Read field back before submit (submit may clear or navigate the form).
        mismatch_note = ""
        readback_mismatch = False
        readback = await self._call_observer(
            tab,
            f"readValue({'null' if target_id is None else target_id})",
            timeout=5.0,
        )
        if isinstance(readback, str):
            matched = (readback == text) if clear else (text in readback)
            if not matched:
                readback_mismatch = True
                if is_password:
                    mismatch_note = f" (readback length mismatch: expected>={len(text)}, got {len(readback)})"
                else:
                    mismatch_note = f" (readback mismatch: field has {readback!r})"

        if submit and readback_mismatch:
            if is_password:
                msg = f"readback length mismatch before submit: expected>={len(text)}, got {len(readback)}"
            else:
                msg = f"readback mismatch before submit: field has {readback!r}"
            return "failed", msg, msg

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
        has_coords = action.get("x") is not None or action.get("y") is not None
        if has_coords:
            vw0, vh0 = self._tab_viewport(tab)
            gx = float(action.get("x") if action.get("x") is not None else vw0 / 2.0)
            gy = float(action.get("y") if action.get("y") is not None else vh0 / 2.0)
            await self._cursor_move(tab, gx, gy, "scroll")
            stale_err = await self._check_stale_viewport(tab)
            if stale_err is not None:
                return "failed", stale_err, stale_err
            vw, vh = self._tab_viewport(tab)
        else:
            cur = await self._measure_viewport(tab)
            if cur is not None:
                tab.viewport = cur
                vw, vh = cur
            else:
                vw, vh = self._tab_viewport(tab)

        x = float(action.get("x") if action.get("x") is not None else vw / 2.0)
        y = float(action.get("y") if action.get("y") is not None else vh / 2.0)

        if "dx" in action or "dy" in action:
            dx = float(action.get("dx") or 0.0)
            dy = float(action.get("dy") or 0.0)
            if not (math.isfinite(dx) and math.isfinite(dy)):
                return "failed", "", "scroll dx/dy must be finite numbers"
        elif "direction" in action:
            direction = str(action["direction"]).lower()
            amount = max(0.25, min(SCROLL_MAX_SCREENS, float(action.get("amount", 0.8))))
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

        # Defence in depth: never move more than 2 viewport widths/heights in one scroll action.
        max_dx = float(vw) * SCROLL_MAX_SCREENS
        max_dy = float(vh) * SCROLL_MAX_SCREENS
        dx = max(-max_dx, min(max_dx, dx))
        dy = max(-max_dy, min(max_dy, dy))

        if not has_coords:
            await self._cursor_move(tab, x, y, "scroll")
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

        await self._cursor_move(tab, fx, fy, "drag")
        stale_err = await self._check_stale_viewport(tab)
        if stale_err is not None:
            return "failed", stale_err, stale_err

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
        dl_seq_before = self._download_seq
        res = await tab.session.send("Page.navigate", {"url": url}, timeout=10.0)
        if res.get("errorText"):
            # Navigating straight to a file ends the navigation with ERR_ABORTED and starts a
            # download instead; that is a success, and act() reports the download.
            if "ERR_ABORTED" in str(res["errorText"]) and await self._download_started_since(dl_seq_before):
                return None
            if tab.last_blocked is not None:
                b_url, b_reason = tab.last_blocked
                return f"blocked navigation to {b_url}: {b_reason} ({res['errorText']})"
            return f"navigation error: {res['errorText']}"
        await self._wait_load_or_dialog(tab, timeout=NAV_LOAD_TIMEOUT_S)
        if tab.last_blocked is not None:
            b_url, b_reason = tab.last_blocked
            return f"blocked navigation to {b_url}: {b_reason}"
        return None

    async def _download_started_since(self, seq: int, *, timeout: float = 1.5) -> bool:
        """True once a download newer than `seq` was seen (its event can trail the navigate reply)."""
        deadline = time.monotonic() + max(0.0, timeout)
        while self._download_seq <= seq:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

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
        settle_ms = 0
        if url.lower() != "about:blank" and tid in self._tabs:
            settle_ms = await self._wait_for_settle(self._tabs[tid])
        changed = _empty_changed()
        changed["new_tab"] = tid
        changed["url"] = True
        changed["dom"] = True
        changed["pixels"] = True
        return {
            "status": "done",
            "detail": f"opened tab {tid} at {url}",
            "changed": changed,
            "settle_ms": settle_ms,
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
        await asyncio.sleep(0.05)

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
            await asyncio.sleep(0.03)

    async def _poll_mutation_count(self, tab: _TabState, *, timeout: float) -> int | None:
        """Read observer.mutationCount(), racing against dialog opening and swallowing CDP errors."""
        if tab.dialog is not None or tab.dialog_event.is_set():
            return None
        obs_task = asyncio.create_task(self._call_observer(tab, "mutationCount()", timeout=timeout))
        dlg_task = asyncio.create_task(tab.dialog_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {obs_task, dlg_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if dlg_task in done:
                self._suppress_task(obs_task)
                return None
            dlg_task.cancel()
            try:
                await dlg_task
            except asyncio.CancelledError:
                pass
            val = await obs_task
            return val if isinstance(val, int) else None
        except asyncio.CancelledError:
            obs_task.cancel()
            dlg_task.cancel()
            raise
        except CDPError:
            return None

    async def _wait_for_settle(self, tab: _TabState) -> int:
        """Wait until observer.mutationCount() stays unchanged for settle_quiet_s, capped at settle_cap_s.

        A JS dialog opening or a CDP error ends the wait quietly. Returns elapsed settle time in ms.
        """
        if (
            tab.dialog is not None
            or tab.dialog_event.is_set()
            or self.settle_quiet_s <= 0.0
            or self.settle_cap_s <= 0.0
        ):
            return 0

        start = time.monotonic()
        cap_deadline = start + self.settle_cap_s
        poll_s = min(SETTLE_POLL_INTERVAL_S, max(0.01, self.settle_quiet_s / 3.0))

        last_count = await self._poll_mutation_count(
            tab, timeout=min(2.0, max(0.05, cap_deadline - time.monotonic()))
        )
        if last_count is None:
            return round((time.monotonic() - start) * 1000)

        quiet_since = time.monotonic()
        while True:
            if tab.dialog is not None or tab.dialog_event.is_set():
                break
            now = time.monotonic()
            if now >= cap_deadline:
                break
            quiet_elapsed = now - quiet_since
            if quiet_elapsed >= self.settle_quiet_s:
                break
            sleep_for = min(poll_s, cap_deadline - now, self.settle_quiet_s - quiet_elapsed)
            if sleep_for > 0:
                try:
                    await asyncio.wait_for(tab.dialog_event.wait(), timeout=sleep_for)
                    break
                except TimeoutError:
                    pass
            if tab.dialog is not None or tab.dialog_event.is_set():
                break
            now = time.monotonic()
            if now >= cap_deadline:
                break
            count = await self._poll_mutation_count(
                tab, timeout=min(2.0, max(0.05, cap_deadline - now))
            )
            if count is None:
                break
            now = time.monotonic()
            if count != last_count:
                last_count = count
                quiet_since = now
            elif (now - quiet_since) >= self.settle_quiet_s:
                break

        return round((time.monotonic() - start) * 1000)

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

    def _tab_viewport(self, tab: _TabState) -> tuple[int, int]:
        return tab.viewport if tab.viewport is not None else self.viewport

    async def _measure_viewport(self, tab: _TabState, *, timeout: float = 3.0) -> tuple[int, int] | None:
        if tab.dialog is not None or tab.session is None:
            return None
        try:
            dims = await self._eval_json(
                tab,
                "({w: Math.round(Number(window.innerWidth) || 0), h: Math.round(Number(window.innerHeight) || 0)})",
                timeout=timeout,
            )
        except CDPError:
            return None
        if isinstance(dims, dict):
            w = int(round(float(dims.get("w") or 0)))
            h = int(round(float(dims.get("h") or 0)))
            if w > 0 and h > 0:
                return (w, h)
        return None

    async def _check_stale_viewport(self, tab: _TabState) -> str | None:
        if tab.dialog is not None:
            return None
        cur = await self._measure_viewport(tab)
        if cur is None:
            return "stale observation: could not measure the window"
        if tab.last_obs is not None:
            obs_vp = tab.last_obs.get("viewport")
            if isinstance(obs_vp, dict):
                obs_w = obs_vp.get("w")
                obs_h = obs_vp.get("h")
                if obs_w and obs_h:
                    if abs(cur[0] - int(round(float(obs_w)))) > 2 or abs(cur[1] - int(round(float(obs_h)))) > 2:
                        tab.viewport = cur
                        return "stale observation: the window was resized"
        tab.viewport = cur
        return None

    async def _check_typing_target_focused(self, tab: _TabState) -> bool:
        if tab.dialog is not None or tab.session is None:
            return False
        try:
            val = await self._eval_json(
                tab,
                "(typeof window.__skydive === 'object' && window.__skydive && "
                "typeof window.__skydive.typingTargetFocused === 'function' "
                "? Boolean(window.__skydive.typingTargetFocused()) : false)",
                timeout=3.0,
            )
            return bool(val)
        except CDPError:
            return False

    async def _type_visible(self, tab: _TabState, text: str) -> str | None:
        """Type text visibly in window mode: 1 code point at a time (~28 ms), chunked above 80 chars.

        Verifies focus/document/dialog before every chunk and aborts cleanly if focus moves.
        """
        assert tab.session is not None
        if len(text) <= TYPE_CHUNK_THRESHOLD:
            chunk_size = 1
        else:
            chunk_size = max(1, math.ceil(len(text) / TYPE_CHUNK_THRESHOLD))
        chunks = [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]
        last_idx = len(chunks) - 1
        total_chars = len(text)
        typed_chars = 0
        url_before = tab.url
        for idx, chunk in enumerate(chunks):
            if tab.dialog is not None or tab.nav_started_event.is_set() or tab.url != url_before:
                return f"focus moved while typing; typed {typed_chars} of {total_chars} characters"
            if not await self._check_typing_target_focused(tab):
                return f"focus moved while typing; typed {typed_chars} of {total_chars} characters"
            await tab.session.send("Input.insertText", {"text": chunk}, timeout=5.0)
            typed_chars += len(chunk)
            if idx < last_idx and tab.dialog is None:
                await asyncio.sleep(self._type_char_delay_s)
        return None

    async def _cursor_move(
        self,
        tab: _TabState,
        x: float,
        y: float,
        label: str = "",
        *,
        wait: bool = True,
    ) -> None:
        if not self._animate_actions or tab.dialog is not None:
            return
        try:
            await self._call_observer(
                tab,
                f"cursor.move({json.dumps(float(x))}, {json.dumps(float(y))}, {json.dumps(label)})",
                timeout=2.0,
            )
        except Exception as exc:
            log.debug("cursor.move failed: %s", exc)
            return
        if wait and self._cursor_move_wait_s > 0:
            await asyncio.sleep(self._cursor_move_wait_s)

    async def _cursor_click(self, tab: _TabState, x: float, y: float) -> None:
        if not self._animate_actions or tab.dialog is not None:
            return
        try:
            await self._call_observer(
                tab,
                f"cursor.click({json.dumps(float(x))}, {json.dumps(float(y))})",
                timeout=2.0,
            )
        except Exception as exc:
            log.debug("cursor.click failed: %s", exc)

    async def _cursor_hide(self, tab: _TabState) -> None:
        if not self._animate_actions or tab.dialog is not None or tab.session is None:
            return
        try:
            await self._eval_json(
                tab,
                "(window.__skydive && window.__skydive.cursor ? (window.__skydive.cursor.hide(), true) : false)",
                timeout=1.0,
            )
        except Exception as exc:
            log.debug("cursor.hide failed: %s", exc)

    async def _capture_screenshot(
        self,
        tab: _TabState,
        *,
        timeout: float = SCREENSHOT_TIMEOUT_S,
    ) -> tuple[dict[str, Any] | None, str | None]:
        assert tab.session is not None
        vw, vh = self._tab_viewport(tab)
        await self._cursor_hide(tab)
        try:
            res = await tab.session.send(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 70, "fromSurface": True},
                timeout=timeout,
            )
            b64 = res.get("data")
            if not isinstance(b64, str) or not b64:
                tab.last_pixel_hash = None
                return None, "empty screenshot data"
            # Save the pre-scale raw JPEG hash so the next act() can detect pixel changes
            # without taking a redundant pre-action screenshot.
            tab.last_pixel_hash = hashlib.sha256(b64.encode("ascii")).hexdigest()
            if self.mode == "window":
                b64 = await asyncio.to_thread(_fit_jpeg_b64, b64, vw, vh)
            return {"mime": "image/jpeg", "b64": b64, "w": vw, "h": vh}, None
        except (CDPTimeoutError, CDPCommandError, CDPDisconnected, CDPError) as exc:
            tab.last_pixel_hash = None
            return None, str(exc)

    async def _pixel_hash(self, tab: _TabState, scroll_x: float = 0.0, scroll_y: float = 0.0) -> str | None:
        """Hash a plain JPEG of the current viewport (matching _capture_screenshot params) for pixel-change detection."""
        assert tab.session is not None
        del scroll_x, scroll_y
        await self._cursor_hide(tab)
        try:
            res = await tab.session.send(
                "Page.captureScreenshot",
                {
                    "format": "jpeg",
                    "quality": 70,
                    "fromSurface": True,
                },
                timeout=PIXEL_HASH_TIMEOUT_S,
            )
            data = res.get("data")
            if isinstance(data, str) and data:
                digest = hashlib.sha256(data.encode("ascii")).hexdigest()
                tab.last_pixel_hash = digest
                return digest
        except CDPError:
            pass
        return None

    async def _snapshot_state(self, tab: _TabState, *, capture_pixels: bool | None = False) -> dict[str, Any]:
        """URL, title, DOM mutation count and a pixel hash of the tab.

        capture_pixels: True always takes a fresh screenshot hash; False reuses the hash of the last screenshot
        when there is one (the observation's, or the last post-action check) and takes one only when there is
        none, so `changed.pixels` stays truthful for an action chained after one that changed the DOM; None skips
        pixels (the caller checks them itself)."""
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

        if tab.dialog is not None or capture_pixels is None:
            pixels = None
        elif capture_pixels or tab.last_pixel_hash is None:
            pixels = await self._pixel_hash(tab, scroll_x, scroll_y)
        else:
            pixels = tab.last_pixel_hash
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
        after = await self._snapshot_state(tab, capture_pixels=None)
        url_changed = after["url"] != before["url"]
        title_changed = after["title"] != before["title"]
        dom_changed = url_changed or (
            before["dom"] is not None
            and after["dom"] is not None
            and after["dom"] != before["dom"]
        )
        dialog_changed = after["dialog"] != before["dialog"]

        if url_changed or dom_changed or dialog_changed or new_tab_id is not None:
            # A higher-level signal already proved a change: skip the extra pixel-hash screenshot.
            tab.last_pixel_hash = None
            pixels_changed = False
        elif tab.dialog is None and before["pixels"] is not None:
            after_pixels = await self._pixel_hash(tab)
            pixels_changed = after_pixels is not None and after_pixels != before["pixels"]
        else:
            pixels_changed = False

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
