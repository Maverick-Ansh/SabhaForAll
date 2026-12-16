"""Page watches: poll one URL as often as every 30 s and tell the owner the moment it changes.

The adaptive watches in ira.py run a whole web scout and a model call per check, which is right for
"tell me when this gets cheaper anywhere" but far too heavy for "watch this page". A page watch costs
no model calls at all:

  - conditional GET (If-None-Match / If-Modified-Since): an unchanged page is a 304 of a few hundred bytes
  - otherwise the page's text (or only the text around `match`, a keyword or regex) is normalised and
    hashed; clock times and "5 minutes ago" are masked so a ticking page is not a change
  - a change produces a short added/removed summary, an `ira.poll.changed` bus event, a chat line and
    (rate-limited) a ring to the owner. `notify_on` can be "change", "appear" (the match shows up) or
    "disappear" (it goes away: "Out of stock" disappearing)
  - errors back off exponentially (up to 30 min); 429 and Retry-After are honoured

API  GET/POST /api/ira/polls  ·  POST /api/ira/polls/{id}/check|pause|resume  ·  DELETE /api/ira/polls/{id}
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import ClientSession, ClientTimeout, web

from . import webtools
from .util import ApiError, new_id, now, short

log = logging.getLogger("sabha.ira_poll")

MIN_EVERY_S = 30
MAX_EVERY_S = 24 * 3600
MAX_WATCHES = 40
ALERT_GAP_S = 300  # at most one ring per watch per 5 min; every change is still recorded
WINDOW = 160  # characters kept either side of a match
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?\b|\b\d+\s+(?:sec|second|min|minute|hour)s?\s+ago\b", re.I)


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", _CLOCK.sub("·", text)).strip()


def focus(text: str, match: str) -> tuple[str, bool]:
    """The part of the page that matters: windows around `match` (keyword, or /regex/), or everything."""
    if not match:
        return text, True
    if len(match) > 2 and match.startswith("/") and match.endswith("/"):
        try:
            rx = re.compile(match[1:-1], re.I)
        except re.error:
            rx = re.compile(re.escape(match[1:-1]), re.I)
    else:
        rx = re.compile(re.escape(match), re.I)
    spans = [(max(0, m.start() - WINDOW), min(len(text), m.end() + WINDOW)) for m in rx.finditer(text)][:12]
    if not spans:
        return "", False
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return " … ".join(text[a:b] for a, b in merged), True


def summarise(old: str, new: str, limit: int = 3) -> str:
    split = lambda s: [x.strip() for x in re.split(r"(?<=[.!?])\s+|\s…\s", s) if x.strip()]  # noqa: E731
    added, removed = [], []
    for line in difflib.ndiff(split(old), split(new)):
        if line.startswith("+ "):
            added.append(line[2:])
        elif line.startswith("- "):
            removed.append(line[2:])
    out = [f"+ {short(x, 140)}" for x in added[:limit]] + [f"- {short(x, 140)}" for x in removed[:max(1, limit - 1)]]
    return "\n".join(out) or "the page text changed"


def check_url(url: str) -> str:
    u = (url or "").strip()
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ApiError(400, "url must be an http(s) address")
    return u


class PagePoller:
    def __init__(self, ira):
        self.ira = ira
        self.path = Path(ira.dir) / "polls.json"
        self.polls: dict[str, dict] = self._load()
        self._task: asyncio.Task | None = None
        self._http: ClientSession | None = None
        self._wake = asyncio.Event()
        self._sem = asyncio.Semaphore(4)
        self._running: set[str] = set()

    # ---- persistence
    def _load(self) -> dict:
        try:
            return {p["id"]: p for p in json.loads(self.path.read_text("utf-8"))}
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(list(self.polls.values()), indent=1), "utf-8")
        os.replace(tmp, self.path)

    # ---- api
    def list(self) -> list[dict]:
        return sorted((self.public(p) for p in self.polls.values()), key=lambda p: p["created_ts"])

    @staticmethod
    def public(p: dict) -> dict:
        return {k: v for k, v in p.items() if k not in ("text", "etag", "last_modified")}

    def create(self, body: dict) -> dict:
        url = check_url(str(body.get("url") or ""))
        if len(self.polls) >= MAX_WATCHES:
            raise ApiError(400, f"at most {MAX_WATCHES} page watches")
        try:
            every = int(body.get("every_s") or 120)
        except (TypeError, ValueError):
            raise ApiError(400, "every_s must be a number of seconds") from None
        notify_on = str(body.get("notify_on") or "change")
        if notify_on not in ("change", "appear", "disappear"):
            raise ApiError(400, "notify_on is change, appear or disappear")
        match = str(body.get("match") or "").strip()[:200]
        if notify_on != "change" and not match:
            raise ApiError(400, "appear/disappear needs a match")
        p = {"id": new_id("pw"), "url": url, "label": short(str(body.get("label") or urlparse(url).netloc), 80),
             "every_s": max(MIN_EVERY_S, min(MAX_EVERY_S, every)), "match": match, "notify_on": notify_on,
             "status": "active", "created_ts": now(), "next_ts": time.time(), "polls": 0, "not_modified": 0,
             "changes": 0, "errors": 0, "last_ts": 0, "last_change_ts": 0, "last_alert_ts": 0, "present": None,
             "digest": "", "text": "", "etag": "", "last_modified": "", "last_summary": "", "last_error": ""}
        self.polls[p["id"]] = p
        self._save()
        self._wake.set()
        return self.public(p)

    def get(self, pid: str) -> dict:
        if pid not in self.polls:
            raise ApiError(404, "no such page watch")
        return self.polls[pid]

    def set_status(self, pid: str, status: str) -> dict:
        p = self.get(pid)
        p["status"] = status
        if status == "active":
            p["next_ts"] = time.time()
            self._wake.set()
        self._save()
        return self.public(p)

    def delete(self, pid: str) -> None:
        self.get(pid)
        del self.polls[pid]
        self._save()

    # ---- polling
    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def _loop(self) -> None:
        while True:
            t = time.time()
            due = [p for p in self.polls.values() if p["status"] == "active" and p["next_ts"] <= t and p["id"] not in self._running]
            for p in due:
                self._running.add(p["id"])
                asyncio.create_task(self._guarded(p))
            nxt = min((p["next_ts"] for p in self.polls.values() if p["status"] == "active"), default=t + 30)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.5, min(30.0, nxt - time.time())))
            except asyncio.TimeoutError:
                pass

    async def _guarded(self, p: dict) -> None:
        try:
            async with self._sem:
                await self.poll(p)
        except Exception as e:  # a bad page never stops the loop
            log.warning("page watch %s failed: %s", p.get("id"), e)
        finally:
            self._running.discard(p["id"])
            self._wake.set()

    async def poll(self, p: dict) -> dict:
        """One check. Returns {"changed", "status", ...}; schedules the next one.

        A check started by hand (the API, Ira's tool) marks the watch as running so the background loop
        does not check it at the same moment and alert twice.
        """
        self._running.add(p["id"])
        try:
            return await self._poll(p)
        finally:
            self._running.discard(p["id"])

    async def _poll(self, p: dict) -> dict:
        if self._http is None or self._http.closed:
            self._http = ClientSession(timeout=ClientTimeout(total=20, sock_connect=8))
        headers = {"User-Agent": webtools.UA, "Accept-Language": "en"}
        if p.get("etag"):
            headers["If-None-Match"] = p["etag"]
        if p.get("last_modified"):
            headers["If-Modified-Since"] = p["last_modified"]
        p["polls"] += 1
        p["last_ts"] = now()
        jitter = random.uniform(0.9, 1.1)
        try:
            async with self._http.get(p["url"], headers=headers, allow_redirects=True) as r:
                if r.status == 304:
                    p["not_modified"] += 1
                    p["errors"] = 0
                    p["next_ts"] = time.time() + p["every_s"] * jitter
                    self._save()
                    return {"changed": False, "status": 304}
                if r.status == 429 or r.status >= 500:
                    ra = r.headers.get("Retry-After", "")
                    raise _Backoff(f"HTTP {r.status}", float(ra) if ra.isdigit() else None)
                if r.status >= 400:
                    raise _Backoff(f"HTTP {r.status}", None)
                raw = await r.content.read(3_000_000)
                ctype = r.headers.get("Content-Type", "")
                etag, lm = r.headers.get("ETag", ""), r.headers.get("Last-Modified", "")
        except _Backoff as b:
            return self._fail(p, str(b), b.retry_after)
        except Exception as e:  # DNS, TLS, timeouts, resets
            return self._fail(p, f"{type(e).__name__}: {short(str(e), 120)}", None)
        page = raw.decode("utf-8", "replace")
        text = webtools.html_to_text(page)[1] if "html" in ctype or page.lstrip()[:1] == "<" else page
        region, present = focus(normalise(text), p["match"])
        digest = hashlib.sha1(region.encode("utf-8", "replace")).hexdigest()
        first = not p["digest"]
        changed = not first and digest != p["digest"]
        was_present = p.get("present")
        p.update(etag=etag, last_modified=lm, errors=0, last_error="", present=present,
                 next_ts=time.time() + p["every_s"] * jitter)
        result = {"changed": changed, "status": 200, "present": present}
        if changed:
            p["changes"] += 1
            p["last_change_ts"] = now()
            p["last_summary"] = summarise(p["text"], region)
            result["summary"] = p["last_summary"]
            wanted = (p["notify_on"] == "change" or (p["notify_on"] == "appear" and present and not was_present)
                      or (p["notify_on"] == "disappear" and not present and was_present))
            result["alert"] = wanted
            if wanted:
                await self._alert(p)
        p["digest"], p["text"] = digest, region[:20000]
        self._save()
        return result

    def _fail(self, p: dict, why: str, retry_after: float | None) -> dict:
        p["errors"] += 1
        p["last_error"] = why
        back = min(1800.0, p["every_s"] * (2 ** min(p["errors"], 6)))
        p["next_ts"] = time.time() + max(back, retry_after or 0)
        self._save()
        return {"changed": False, "status": "error", "error": why}

    async def _alert(self, p: dict) -> None:
        what = {"appear": f"“{p['match']}” appeared", "disappear": f"“{p['match']}” is gone"}.get(p["notify_on"], "changed")
        msg = f"{p['label']} {what}.\n{p['last_summary']}\n{p['url']}"
        hub = self.ira.hub
        hub.bus.emit("ira.poll.changed", {"poll": self.public(p)})
        self.ira._append_chat({"role": "assistant", "text": f"Page watch: **{p['label']}** {what}.\n\n{p['last_summary']}\n\n{p['url']}",
                               "ts": now()})
        if time.time() - (p.get("last_alert_ts") or 0) >= ALERT_GAP_S:
            p["last_alert_ts"] = time.time()
            try:
                await self.ira.ring_owner(title=f"Page watch: {p['label']}", body=short(msg, 700), task_id=p["id"], urgent=False)
            except Exception as e:  # no channel configured: the chat line and the bus event still landed
                log.info("page watch ring skipped: %s", e)


class _Backoff(Exception):
    def __init__(self, msg: str, retry_after: float | None):
        super().__init__(msg)
        self.retry_after = retry_after


def add_routes(router: web.UrlDispatcher, hub_of, body_of) -> None:
    def poller(request) -> PagePoller:
        return hub_of(request).ira.polls

    async def list_polls(request):
        return web.json_response({"polls": poller(request).list()})

    async def create_poll(request):
        return web.json_response(poller(request).create(await body_of(request)), status=201)

    async def check_now(request):
        pp = poller(request)
        p = pp.get(request.match_info["id"])
        out = await pp.poll(p)
        return web.json_response({**out, "poll": pp.public(p)})

    async def pause(request):
        return web.json_response(poller(request).set_status(request.match_info["id"], "paused"))

    async def resume(request):
        return web.json_response(poller(request).set_status(request.match_info["id"], "active"))

    async def delete(request):
        poller(request).delete(request.match_info["id"])
        return web.json_response({"ok": True})

    router.add_get("/api/ira/polls", list_polls)
    router.add_post("/api/ira/polls", create_poll)
    router.add_post("/api/ira/polls/{id}/check", check_now)
    router.add_post("/api/ira/polls/{id}/pause", pause)
    router.add_post("/api/ira/polls/{id}/resume", resume)
    router.add_delete("/api/ira/polls/{id}", delete)
