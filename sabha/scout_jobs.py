"""Extended Scout jobs: long web searches that run on their own and report back.

An extended search keeps going wave after wave (sabha/web_research.py, EXTENDED) for up to 15 minutes, far
longer than a chat turn should wait. A job runs it detached: the caller gets a receipt at once, the job's
progress is saved as it goes, Stop seals what was found so far, and when it ends the owner hears about it
in Ira's chat, on the bus, and on their phone if a channel is set up.

Jobs live in data_dir/web_research/jobs/<id>.json. A job that was running when the hub stopped is marked
interrupted on the next start (its searches are gone with the process; it is not resumed).

Routes:
  POST /api/web-research/jobs              {query, mode?, max_waves?, time_budget_s?} -> 202 job
  GET  /api/web-research/jobs              -> {jobs: [...]}
  GET  /api/web-research/jobs/{id}         -> job
  POST /api/web-research/jobs/{id}/cancel  -> job
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from aiohttp import web

from .util import ApiError, new_id, now, short

log = logging.getLogger("sabha.scout_jobs")

MAX_RUNNING = 2  # extended searches at once; each one reads up to 30 pages
KEEP = 60  # finished jobs kept on disk
STEPS_KEPT = 40
LIVE = ("queued", "running", "cancelling")


class ScoutJobs:
    def __init__(self, hub):
        self.hub = hub
        self.dir = Path(hub.cfg.data_dir) / "web_research" / "jobs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, dict] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self._cancel: set[str] = set()
        for p in sorted(self.dir.glob("*.json")):
            try:
                job = json.loads(p.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict) or not job.get("id"):
                continue
            if job.get("status") in LIVE:  # the process that ran it is gone
                job["status"] = "interrupted"
                job["stop_reason"] = "interrupted"
                job["ended_ts"] = now()
                self._write(job)
            self.jobs[job["id"]] = job

    # ---- storage
    def _write(self, job: dict) -> None:
        job["updated_ts"] = now()
        path = self.dir / f"{job['id']}.json"
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(job, ensure_ascii=False), "utf-8")
            tmp.replace(path)
        except OSError as e:
            log.warning("scout job %s not saved: %s", job["id"], e)

    def _prune(self) -> None:
        done = sorted((j for j in self.jobs.values() if j.get("status") not in LIVE), key=lambda j: j.get("created_ts") or 0)
        for j in done[:-KEEP] if len(done) > KEEP else []:
            self.jobs.pop(j["id"], None)
            try:
                (self.dir / f"{j['id']}.json").unlink()
            except OSError:
                pass

    @staticmethod
    def public(job: dict) -> dict:
        return {k: v for k, v in job.items() if not k.startswith("_")}

    def list(self) -> list[dict]:
        return [self.public(j) for j in sorted(self.jobs.values(), key=lambda j: j.get("created_ts") or 0, reverse=True)]

    def get(self, jid: str) -> dict:
        job = self.jobs.get(jid)
        if not job:
            raise ApiError(404, f"no scout job {jid}")
        return self.public(job)

    # ---- running
    def start(self, query: str, *, mode: str = "", max_waves: int = 0, time_budget_s: float = 0,
              notify: bool = True, source: str = "api") -> dict:
        q = " ".join(str(query or "").split())[:500]
        if not q:
            raise ApiError(400, "query must be non-empty")
        running = [j for j in self.jobs.values() if j.get("status") in LIVE]
        if len(running) >= MAX_RUNNING:
            raise ApiError(429, f"{len(running)} extended searches are already running; stop one or wait for it")
        job = {
            "id": new_id("sj"), "query": q, "mode": str(mode or ""), "depth": "extended", "source": source,
            "status": "running", "created_ts": now(), "started_ts": now(), "ended_ts": None,
            "max_waves": int(max_waves or 0), "time_budget_s": float(time_budget_s or 0), "notify": bool(notify),
            "steps": [], "waves": [], "run_id": "", "stop_reason": "", "stats": {}, "summary": "", "error": "",
        }
        self.jobs[job["id"]] = job
        self._write(job)
        self.hub.bus.emit("scout.job", {"job": self.public(job)})
        self.tasks[job["id"]] = asyncio.create_task(self._run(job))
        self._prune()
        return self.public(job)

    def cancel(self, jid: str) -> dict:
        job = self.jobs.get(jid)
        if not job:
            raise ApiError(404, f"no scout job {jid}")
        if job.get("status") in ("queued", "running"):
            self._cancel.add(jid)
            job["status"] = "cancelling"
            self._write(job)
            self.hub.bus.emit("scout.job", {"job": self.public(job)})
        return self.public(job)

    async def _run(self, job: dict) -> None:
        jid = job["id"]
        last_save = [0.0]

        def progress(msg: str, detail: dict) -> None:
            job["steps"].append({"t": round(time.time() - (job["started_ts"] or time.time()), 1), "msg": short(msg, 200),
                                 **{k: v for k, v in (detail or {}).items() if k in ("phase", "round", "gap")}})
            job["steps"] = job["steps"][-STEPS_KEPT:]
            if detail.get("phase") == "search":
                job["waves"].append({"wave": detail.get("round"), "queries": list(detail.get("queries") or [])[:5]})
            self.hub.bus.emit("scout.job.step", {"id": jid, "msg": short(msg, 200), "phase": detail.get("phase", "")})
            if time.time() - last_save[0] > 2:  # progress survives a crash without writing on every line
                last_save[0] = time.time()
                self._write(job)

        try:
            rec = await self.hub.web_research.run(
                job["query"], mode=job["mode"], depth="extended", max_rounds=job["max_waves"] or 0,
                time_budget_s=job["time_budget_s"] or None, cancel=lambda: jid in self._cancel,
                progress_cb=progress, save=True,
            )
            job["run_id"] = rec["id"]
            job["status"] = "cancelled" if rec.get("status") == "cancelled" else "done"
            job["stop_reason"] = rec.get("stop_reason") or ""
            job["waves"] = rec.get("waves") or job["waves"]
            job["stats"] = rec.get("stats") or {}
            job["summary"] = _summary(rec)
        except asyncio.CancelledError:
            job["status"], job["stop_reason"] = "interrupted", "interrupted"
            job["ended_ts"] = now()
            self._write(job)
            raise
        except Exception as e:
            log.exception("scout job %s failed", jid)
            job["status"], job["error"] = "failed", short(str(e) or type(e).__name__, 300)
        finally:
            self._cancel.discard(jid)
            self.tasks.pop(jid, None)
        job["ended_ts"] = now()
        self._write(job)
        self.hub.bus.emit("scout.job", {"job": self.public(job)})
        if job["notify"]:
            await self._tell_owner(job)

    async def _tell_owner(self, job: dict) -> None:
        ira = getattr(self.hub, "ira", None)
        if ira is None:
            return
        if job["status"] == "failed":
            text = f"The long search on **{job['query']}** failed: {job['error']}"
        else:
            st = job.get("stats") or {}
            how = {"cancelled": "stopped as you asked", "saturated": "stopped once new waves found nothing new",
                   "sufficient": "had enough to answer", "budget_time": "used its time budget",
                   "budget_pages": "read its page budget", "budget_queries": "ran its query budget"}.get(job["stop_reason"], "finished")
            text = (f"The long search on **{job['query']}** {how}: {st.get('rounds', 0)} waves, "
                    f"{st.get('pages_read', 0)} pages read, {st.get('urls_scanned', 0)} sources seen. "
                    f"The report is saved as Web Scout `{job['run_id']}`.\n\n{job['summary']}")
        try:
            ira._append_chat({"role": "assistant", "text": text, "ts": now(), "kind": "scout_job", "ref": {"scout_job": job["id"],
                              "web_scout_id": job.get("run_id") or ""}})
        except Exception as e:
            log.info("scout job chat line skipped: %s", e)
        try:
            await ira.ring_owner(title=f"Search done: {short(job['query'], 80)}", body=short(text, 700), task_id=job["id"], urgent=False)
        except Exception as e:  # no channel set up: the chat line and the bus event still landed
            log.info("scout job ring skipped: %s", e)

    async def close(self) -> None:
        tasks = list(self.tasks.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass


def _summary(rec: dict) -> str:
    offers = rec.get("offers") or []
    if offers:
        o = offers[0]
        return f"Lowest verified: {o.get('price_raw') or o.get('price')} at {o.get('merchant')}."
    report = str(rec.get("report") or "")
    lines = [ln.strip("#*- ").strip() for ln in report.splitlines() if ln.strip() and not ln.startswith("###")]
    return short(" ".join(lines[:3]), 400)


def add_routes(router: web.UrlDispatcher, hub_of, body_of) -> None:
    """Register before /api/web-research/{id}, so "jobs" is never read as a run id."""

    def jobs(req) -> ScoutJobs:
        return hub_of(req).scout_jobs

    async def create(request):
        b = await body_of(request)
        try:
            waves = int(b.get("max_waves") or 0)
            budget = float(b.get("time_budget_s") or 0)
        except (TypeError, ValueError):
            raise ApiError(400, "max_waves and time_budget_s must be numbers")
        job = jobs(request).start(str(b.get("query") or ""), mode=str(b.get("mode") or ""), max_waves=waves,
                                  time_budget_s=budget, notify=bool(b.get("notify", True)), source="api")
        return web.json_response(job, status=202)

    async def list_(request):
        return web.json_response({"jobs": jobs(request).list()})

    async def get_(request):
        return web.json_response(jobs(request).get(request.match_info["id"]))

    async def cancel(request):
        return web.json_response(jobs(request).cancel(request.match_info["id"]))

    router.add_post("/api/web-research/jobs", create)
    router.add_get("/api/web-research/jobs", list_)
    router.add_get("/api/web-research/jobs/{id}", get_)
    router.add_post("/api/web-research/jobs/{id}/cancel", cancel)
