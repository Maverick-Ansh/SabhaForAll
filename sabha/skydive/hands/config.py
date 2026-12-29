"""Local configuration, DPAPI-protected key storage, and persistent state for Sabha Skydive hands.

Paths (docs/SKYDIVE.md section 6):
- Config dir: `<home>/.sabha-skydive/`
  - `config.json`  (pairing key DPAPI-protected on Windows, ntfy server, mode, console port/token, etc.)
  - `policy.json`  (deny domains, sensitive domains, extra risky words, task limits)
  - `state.json`   (STOP latch, last good hub URL, last boot id, used client ids)
- Data dir: `<home>/SabhaSkydive/`
  - `chrome-agent/`
  - `chrome-launcher/`
  - `logs/actions.jsonl`

Standard library only (ctypes Win32 DPAPI on Windows).
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import math
import os
import secrets
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sabha.skydive import protocol

DPAPI_PREFIX = "dpapi:"
CRYPTPROTECT_UI_FORBIDDEN = 0x1
DEFAULT_CONSOLE_PORT = 47900
DEFAULT_NTFY_SERVER = "https://ntfy.sh"
DEFAULT_DOWNLOAD_MAX_MB = 1024
DEFAULT_PACE = "fast"
PACE_PRESETS: dict[str, tuple[float, float, float]] = {
    "fast": (0.2, 1.5, 0.15),
    "careful": (0.6, 4.0, 1.2),
}
DEFAULT_SETTLE_QUIET_S, DEFAULT_SETTLE_CAP_S, DEFAULT_MIN_ACTION_GAP_S = PACE_PRESETS[DEFAULT_PACE]
MAX_USED_CLIENT_IDS = 500


def pace_defaults(pace: str) -> tuple[float, float, float]:
    """Return `(settle_quiet_s, settle_cap_s, min_action_gap_s)` for a pace preset."""
    key = str(pace or DEFAULT_PACE).strip().lower()
    return PACE_PRESETS.get(key, PACE_PRESETS[DEFAULT_PACE])


def default_config_dir() -> Path:
    env = os.environ.get("SKYDIVE_CONFIG_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".sabha-skydive").resolve()


def default_data_dir() -> Path:
    env = os.environ.get("SKYDIVE_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "SabhaSkydive").resolve()


# ------------------------------------------------------------------ Windows DPAPI


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_protect(data: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("DPAPI is only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()

    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "SabhaSkydiveKey",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptProtectData failed (error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("DPAPI is only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    buf = ctypes.create_string_buffer(blob, len(blob))
    blob_in = _DataBlob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData failed (error {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect_secret(plaintext: str) -> str:
    """Protect a secret string using DPAPI on Windows, or return raw text for 0600 storage elsewhere."""
    if not plaintext:
        return ""
    if sys.platform == "win32":
        sealed = _dpapi_protect(plaintext.encode("utf-8"))
        return DPAPI_PREFIX + base64.b64encode(sealed).decode("ascii")
    return plaintext


def unprotect_secret(stored: str) -> str:
    """Unprotect a stored secret string."""
    if not stored:
        return ""
    if stored.startswith(DPAPI_PREFIX):
        raw = base64.b64decode(stored[len(DPAPI_PREFIX) :])
        return _dpapi_unprotect(raw).decode("utf-8")
    return stored


# ------------------------------------------------------------------ atomic JSON I/O


def _chmod_owner_only(path: Path) -> None:
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def atomic_write_json(path: Path, data: dict[str, Any], *, secret: bool = False) -> None:
    """Atomically write JSON to `path`, applying 0600 permissions on POSIX when `secret=True`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32" and secret:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if secret and sys.platform != "win32":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        if secret:
            _chmod_owner_only(path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_nonneg_float(raw_val: Any, default: float) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        return default
    try:
        val = float(raw_val)
        if math.isnan(val) or math.isinf(val) or val < 0.0:
            return default
        return val
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ HandsConfig & HandsState


@dataclass
class HandsConfig:
    config_dir: Path = field(default_factory=default_config_dir)
    data_dir: Path = field(default_factory=default_data_dir)
    key_stored: str = ""
    ntfy_server: str = DEFAULT_NTFY_SERVER
    hub_url_override: str = ""
    chrome_path: str | None = None
    mode: str = "headless"
    console_port: int = DEFAULT_CONSOLE_PORT
    console_token: str = ""
    accept_ui_tasks: bool = False
    kaggle_notebook_url: str = ""
    show_actions: bool = True
    download_max_mb: int | float = DEFAULT_DOWNLOAD_MAX_MB
    pace: str = DEFAULT_PACE
    settle_quiet_s: float | None = None
    settle_cap_s: float | None = None
    min_action_gap_s: float | None = None

    def __post_init__(self) -> None:
        p = str(self.pace or DEFAULT_PACE).strip().lower()
        self.pace = p if p in PACE_PRESETS else DEFAULT_PACE
        pq, pc, pg = PACE_PRESETS[self.pace]
        if self.settle_quiet_s is None:
            self.settle_quiet_s = pq
        if self.settle_cap_s is None:
            self.settle_cap_s = pc
        if self.min_action_gap_s is None:
            self.min_action_gap_s = pg

    @property
    def config_path(self) -> Path:
        return self.config_dir / "config.json"

    @property
    def policy_path(self) -> Path:
        return self.config_dir / "policy.json"

    @property
    def state_path(self) -> Path:
        return self.config_dir / "state.json"

    @property
    def agent_profile_dir(self) -> Path:
        return self.data_dir / "chrome-agent"

    @property
    def launcher_profile_dir(self) -> Path:
        return self.data_dir / "chrome-launcher"

    @property
    def actions_log_path(self) -> Path:
        return self.data_dir / "logs" / "actions.jsonl"

    @property
    def paired(self) -> bool:
        return bool(self.key_stored)

    def get_key_bytes(self) -> bytes | None:
        if not self.key_stored:
            return None
        raw_hex = unprotect_secret(self.key_stored)
        return protocol.parse_key(raw_hex)

    def set_key_hex(self, key_hex: str) -> None:
        # Validate format before sealing.
        protocol.parse_key(key_hex)
        self.key_stored = protect_secret(key_hex.strip().lower())

    def to_dict(self) -> dict[str, Any]:
        pq, pc, pg = PACE_PRESETS[self.pace]
        out: dict[str, Any] = {
            "key": self.key_stored,
            "ntfy_server": self.ntfy_server,
            "hub_url_override": self.hub_url_override,
            "chrome_path": self.chrome_path,
            "mode": self.mode,
            "console_port": self.console_port,
            "console_token": self.console_token,
            "accept_ui_tasks": self.accept_ui_tasks,
            "kaggle_notebook_url": self.kaggle_notebook_url,
            "show_actions": self.show_actions,
            "download_max_mb": self.download_max_mb,
            "pace": self.pace,
        }
        if self.settle_quiet_s != pq:
            out["settle_quiet_s"] = self.settle_quiet_s
        if self.settle_cap_s != pc:
            out["settle_cap_s"] = self.settle_cap_s
        if self.min_action_gap_s != pg:
            out["min_action_gap_s"] = self.min_action_gap_s
        return out

    def save(self) -> None:
        if not self.console_token:
            self.console_token = secrets.token_hex(24)
        atomic_write_json(self.config_path, self.to_dict(), secret=True)

    @classmethod
    def load(
        cls,
        config_dir: Path | None = None,
        data_dir: Path | None = None,
        *,
        create: bool = True,
    ) -> HandsConfig:
        cdir = (config_dir or default_config_dir()).resolve()
        ddir = (data_dir or default_data_dir()).resolve()
        raw = read_json_dict(cdir / "config.json")

        mode = str(raw.get("mode") or "headless")
        if mode not in ("headless", "window"):
            mode = "headless"

        port_raw = raw.get("console_port", DEFAULT_CONSOLE_PORT)
        try:
            port = int(port_raw)
            if not (0 <= port <= 65535):
                port = DEFAULT_CONSOLE_PORT
        except (TypeError, ValueError):
            port = DEFAULT_CONSOLE_PORT

        token = str(raw.get("console_token") or "").strip()
        need_save = not (cdir / "config.json").is_file()
        if not token:
            token = secrets.token_hex(24)
            need_save = True

        dl_max_raw = raw.get("download_max_mb", DEFAULT_DOWNLOAD_MAX_MB)
        try:
            dl_max_f = float(dl_max_raw)
            if dl_max_f <= 0:
                dl_max_f = float(DEFAULT_DOWNLOAD_MAX_MB)
        except (TypeError, ValueError):
            dl_max_f = float(DEFAULT_DOWNLOAD_MAX_MB)
        download_max_mb: int | float = int(dl_max_f) if dl_max_f.is_integer() else dl_max_f

        raw_pace = str(raw.get("pace") or DEFAULT_PACE).strip().lower()
        pace = raw_pace if raw_pace in PACE_PRESETS else DEFAULT_PACE
        pq, pc, pg = PACE_PRESETS[pace]

        cfg = cls(
            config_dir=cdir,
            data_dir=ddir,
            key_stored=str(raw.get("key") or ""),
            ntfy_server=str(raw.get("ntfy_server") or DEFAULT_NTFY_SERVER).rstrip("/"),
            hub_url_override=str(raw.get("hub_url_override") or "").strip(),
            chrome_path=str(raw["chrome_path"]) if raw.get("chrome_path") else None,
            mode=mode,
            console_port=port,
            console_token=token,
            accept_ui_tasks=bool(raw.get("accept_ui_tasks", False)),
            kaggle_notebook_url=str(raw.get("kaggle_notebook_url") or "").strip(),
            show_actions=bool(raw.get("show_actions", True)),
            download_max_mb=download_max_mb,
            pace=pace,
            settle_quiet_s=_parse_nonneg_float(raw.get("settle_quiet_s"), pq),
            settle_cap_s=_parse_nonneg_float(raw.get("settle_cap_s"), pc),
            min_action_gap_s=_parse_nonneg_float(raw.get("min_action_gap_s"), pg),
        )
        if create and need_save:
            cfg.save()
        return cfg


@dataclass
class HandsState:
    path: Path
    stopped: bool = False
    last_hub_url: str = ""
    last_boot: str = ""
    last_ts: float = 0.0
    used_client_ids: list[str] = field(default_factory=list)

    def save(self) -> None:
        if len(self.used_client_ids) > MAX_USED_CLIENT_IDS:
            self.used_client_ids = self.used_client_ids[-MAX_USED_CLIENT_IDS:]
        atomic_write_json(
            self.path,
            {
                "stopped": bool(self.stopped),
                "last_hub_url": self.last_hub_url,
                "last_boot": self.last_boot,
                "last_ts": float(self.last_ts),
                "used_client_ids": list(self.used_client_ids),
            },
        )

    def mark_client_id_used(self, client_id: str) -> None:
        if client_id and client_id not in self.used_client_ids:
            self.used_client_ids.append(client_id)
            self.save()

    @classmethod
    def load(cls, path: Path) -> HandsState:
        raw = read_json_dict(path)
        used = raw.get("used_client_ids")
        used_list = [str(x) for x in used] if isinstance(used, list) else []
        try:
            last_ts = float(raw.get("last_ts") or 0.0)
        except (TypeError, ValueError):
            last_ts = 0.0
        return cls(
            path=path,
            stopped=bool(raw.get("stopped", False)),
            last_hub_url=str(raw.get("last_hub_url") or ""),
            last_boot=str(raw.get("last_boot") or ""),
            last_ts=last_ts,
            used_client_ids=used_list[-MAX_USED_CLIENT_IDS:],
        )
