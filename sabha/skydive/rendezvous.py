"""How the laptop finds the box: sealed announcements on an ntfy topic (docs/SKYDIVE.md 3.2).

The hub publishes its bare public origin, sealed with the pairing key, every few minutes and whenever it changes.
The hands keep one streaming subscription and remember the newest announcement they can open. ntfy is used for
discovery only: whoever reads the topic sees ciphertext, and a forged message does not open.

Shared by both sides; standard library + aiohttp + cryptography (through protocol).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from typing import Callable
from urllib.parse import urlsplit

import aiohttp

from . import protocol

log = logging.getLogger("sabha.skydive.rendezvous")

NTFY_DEFAULT = "https://ntfy.sh"
REPUBLISH_S = 600.0
SINCE = "25m"  # matches protocol.RENDEZVOUS_MAX_AGE_S: older announcements are from a tunnel that is gone
MAX_LINE = 64 * 1024


def bare_origin(url: str, allow_http_loopback: bool = False) -> str | None:
    """`https://host[:port]` when `url` is a plain origin (no credentials, path, query or fragment), else None."""
    try:
        parts = urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        return None
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and allow_http_loopback and host in ("127.0.0.1", "localhost", "::1"):
        pass
    else:
        return None
    netloc = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{netloc}" + (f":{port}" if port else "")


def _server(server: str | None) -> str:
    return (server or os.environ.get("SKYDIVE_NTFY") or NTFY_DEFAULT).rstrip("/")


def _retry_after(resp: aiohttp.ClientResponse, fallback: float) -> float:
    try:
        return max(1.0, min(600.0, float(resp.headers.get("Retry-After", ""))))
    except ValueError:
        return fallback


class Publisher:
    """Hub side. `set_url` once the tunnel is up; `start` publishes until `stop`."""

    def __init__(self, key: bytes, boot_id: str, server: str | None = None, interval_s: float = REPUBLISH_S,
                 allow_http_loopback: bool = False):
        self.key = key
        self.boot_id = boot_id
        self.server = _server(server)
        self.topic = protocol.topic(key)
        self.interval_s = interval_s
        self.allow_http_loopback = allow_http_loopback
        self.url = ""
        self.published = 0
        self.last_error = ""
        self._changed = asyncio.Event()
        self._task: asyncio.Task | None = None

    def set_url(self, url: str) -> bool:
        origin = bare_origin(url, self.allow_http_loopback)
        if origin is None:
            log.warning("skydive: not announcing %r: not a bare https origin", (url or "")[:80])
            return False
        if origin != self.url:
            self.url = origin
            self._changed.set()
        return True

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run(), name="skydive-publish")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def publish_once(self, session: aiohttp.ClientSession) -> float:
        """One announcement. Returns how long to wait before the next one."""
        body = protocol.seal_rendezvous(self.key, self.url, box=self.boot_id)
        try:
            async with session.post(f"{self.server}/{self.topic}", data=body.encode("ascii"),
                                    headers={"Content-Type": "text/plain"}) as r:
                if r.status == 429:
                    self.last_error = "ntfy rate limit"
                    return _retry_after(r, 300.0)
                if r.status >= 400:
                    self.last_error = f"ntfy HTTP {r.status}"
                    return 60.0
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            self.last_error = f"{type(e).__name__}"
            return 30.0
        self.published += 1
        self.last_error = ""
        return self.interval_s

    async def _run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                if not self.url:
                    await self._changed.wait()
                self._changed.clear()
                wait = await self.publish_once(session)
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass


class Watcher:
    """Hands side: one streaming subscription; calls `on_announce(doc)` for each newer valid announcement."""

    def __init__(self, key: bytes, on_announce: Callable[[dict], None], server: str | None = None,
                 allow_http_loopback: bool = False):
        self.key = key
        self.on_announce = on_announce
        self.server = _server(server)
        self.topic = protocol.topic(key)
        self.allow_http_loopback = allow_http_loopback
        self.latest: dict | None = None
        self.last_id = ""
        self.state = "idle"  # idle | connecting | listening | backoff
        self.last_error = ""

    def accept(self, line: str | bytes) -> dict | None:
        """One line of ntfy's JSON stream. Returns the announcement when it is valid and newer than the last."""
        if len(line) > MAX_LINE:
            return None
        try:
            ev = json.loads(line)
        except ValueError:
            return None
        if not isinstance(ev, dict) or ev.get("event") != "message" or not isinstance(ev.get("message"), str):
            return None
        if isinstance(ev.get("id"), str):
            self.last_id = ev["id"]
        doc = protocol.open_rendezvous(self.key, ev["message"])
        if doc is None or bare_origin(doc["url"], self.allow_http_loopback) is None:
            return None
        if self.latest and doc["ts"] <= self.latest["ts"]:
            return None
        self.latest = doc
        try:
            self.on_announce(doc)
        except Exception:  # the callback is the daemon's; it must not kill discovery
            log.exception("skydive: announcement callback failed")
        return doc

    async def run(self) -> None:
        backoff = 1.0
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=120)  # ntfy sends keepalives every 45 s
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                since = self.last_id or SINCE
                self.state = "connecting"
                try:
                    async with session.get(f"{self.server}/{self.topic}/json", params={"since": since}) as r:
                        if r.status == 429:
                            self.state, self.last_error = "backoff", "ntfy rate limit"
                            await asyncio.sleep(_retry_after(r, 120.0))
                            continue
                        if r.status != 200:
                            raise aiohttp.ClientResponseError(r.request_info, (), status=r.status, message="ntfy")
                        self.state, self.last_error = "listening", ""
                        backoff = 1.0
                        while True:
                            line = await r.content.readline()
                            if not line:
                                break  # the server closed the stream; reconnect from the last id
                            if line.strip():
                                self.accept(line)
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
                    self.last_error = type(e).__name__
                self.state = "backoff"
                await asyncio.sleep(backoff * (1 + random.random() * 0.3))
                backoff = min(30.0, backoff * 2)


def fresh(doc: dict | None, now: float | None = None) -> bool:
    """Is a remembered announcement still young enough to dial?"""
    if not doc:
        return False
    t = time.time() if now is None else now
    return t - float(doc.get("ts") or 0) <= protocol.RENDEZVOUS_MAX_AGE_S
