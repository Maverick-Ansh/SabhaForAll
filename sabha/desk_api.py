"""REST routes for the drive and desk jobs (PROTOCOL.md sections 23 and 24)."""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

from aiohttp import web

from . import desk_guide
from .util import ApiError, inside


def attachment(name: str) -> str:
    """A download header for any file name: an ASCII fallback plus the exact UTF-8 name (RFC 6266), so a
    Hindi or accented file name arrives intact instead of as mojibake."""
    from urllib.parse import quote

    plain = name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name)}"


def add_routes(router, hub_of, body_of) -> None:
    # ------------------------------------------------------------ drive

    async def drive_list(request):
        return web.json_response(hub_of(request).drive.list())

    async def drive_upload(request):
        """One chunk of an upload: ?name=&offset=&total=, the raw bytes as the body (at most 8 MB)."""
        q = request.query
        try:
            offset, total = int(q.get("offset", "0")), int(q.get("total", "0"))
        except ValueError:
            raise ApiError(400, "offset and total must be integers")
        name = q.get("name", "")
        if not name:
            raise ApiError(400, "name is required")
        data = await request.read()
        out = await asyncio.to_thread(hub_of(request).drive.put_chunk, name, offset, total, data,
                                      create_only="upload" in q, upload_id=q.get("upload", ""))
        return web.json_response(out)

    async def drive_delete(request):
        await asyncio.to_thread(hub_of(request).drive.delete, request.match_info["name"])
        return web.json_response({"ok": True})

    async def drive_file(request):
        drive = hub_of(request).drive
        e = drive.get(request.match_info["name"])
        p = drive.path_of(e)
        if not p.exists():
            raise ApiError(404, "the file is not on this box (cloud only): sync first")
        return web.FileResponse(p, headers={"Content-Disposition": attachment(e["name"])})

    async def drive_table(request):
        """First rows of one table (the app's preview)."""
        from . import desktools
        name = request.match_info["table"]
        try:
            limit = max(1, min(int(request.query.get("limit", "50")), 500))
        except ValueError:
            limit = 50
        cat = desktools.catalog()
        if not any(t["name"] == name for t in cat.get("tables", [])):
            raise ApiError(404, "no such table")
        res = await asyncio.to_thread(desktools.run_sql, f'SELECT * FROM "{name}" LIMIT {limit}', limit, 60, cat)
        return web.json_response(res)

    async def drive_sync(request):
        """Link the cloud copy (create the private dataset if needed), then pull what this box lacks."""
        sync = hub_of(request).drive.sync
        try:
            st = await asyncio.to_thread(sync.link)
            if not st.get("linked"):
                return web.json_response({"sync": st, "pulled": []})
            res = await asyncio.to_thread(sync.pull)
        except Exception as ex:
            sync.state["error"] = str(ex)[:300]
            raise ApiError(502, f"cloud sync failed: {str(ex)[:200]}")
        return web.json_response({"sync": sync.status(), **res})

    async def drive_reingest(request):
        drive = hub_of(request).drive
        drive.get(request.match_info["name"])
        drive.queue_ingest(request.match_info["name"])
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ desk jobs

    async def desk_list(request):
        return web.json_response(hub_of(request).desk.list())

    async def desk_create(request):
        b = await body_of(request)
        return web.json_response(hub_of(request).desk.create(b), status=201)

    async def desk_get(request):
        return web.json_response(hub_of(request).desk.detail(request.match_info["id"]))

    async def desk_page(request):
        hub = hub_of(request)
        job = hub.desk.job(request.match_info["id"])
        name = request.query.get("name", "")
        if job.get("mode") != "review" or name not in job["files"]:
            raise ApiError(404, "Source is not in this review")
        try:
            page = int(request.query.get("page", ""))
        except ValueError:
            raise ApiError(400, "Page must be a number")
        e = hub.drive.get(name)
        if not e.get("text_path"):
            raise ApiError(400, "Use table preview for spreadsheets")
        if e.get("status") != "ready" or e.get("mtime") != job["versions"][name]:
            raise ApiError(409, "Source has changed since review")

        def read():
            path = Path(e["text_path"])
            if path.stat().st_size > 64 * 1024**2:
                raise ApiError(413, "Document is too large for preview")
            pages = _json.loads(path.read_text("utf-8"))
            if page < 1 or page > len(pages):
                raise ApiError(404, "Page not found")
            return " ".join(pages[page - 1]["text"].split())

        text = await asyncio.to_thread(read)
        if e is not hub.drive.index.get(name) or e.get("mtime") != job["versions"][name]:
            raise ApiError(409, "Source has changed since review")
        return web.json_response({"text": text})

    async def desk_stop(request):
        b = await body_of(request)
        return web.json_response(hub_of(request).desk.stop(request.match_info["id"], str(b.get("how") or "finish")))

    async def desk_resume(request):
        b = await body_of(request)
        return web.json_response(hub_of(request).desk.resume(request.match_info["id"], b))

    async def desk_note(request):
        b = await body_of(request)
        return web.json_response(hub_of(request).desk.note(request.match_info["id"], b.get("text", "")))

    async def desk_delete(request):
        await hub_of(request).desk.delete(request.match_info["id"])
        return web.json_response({"ok": True})

    async def desk_file(request):
        desk = hub_of(request).desk
        desk.job(request.match_info["id"])
        root = desk.dir(request.match_info["id"]) / "work"
        target = (root / request.query.get("path", "")).resolve()
        if not inside(root.resolve(), target) or not target.is_file():
            raise ApiError(404, "no such file")
        return web.FileResponse(target, headers={"Content-Disposition": attachment(target.name)})

    async def desk_export(request):
        """report.md, findings, checks, rewards, tasks and every built file, as one zip."""
        desk = hub_of(request).desk
        jid = request.match_info["id"]
        desk.job(jid)
        d = desk.dir(jid)

        def build() -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for name in ("report.md", "findings.jsonl", "checks.json", "rewards.jsonl", "tasks.json", "job.json"):
                    if (d / name).exists():
                        if name == "job.json":
                            z.writestr(name, _json.dumps({k: v for k, v in desk.job(jid).items() if k != "key"}))
                        else:
                            z.write(d / name, name)
                if desk_guide.ready(d / "guide.sqlite", desk.job(jid)):
                    z.writestr("review-log.csv", desk_guide.ledger(d / "guide.sqlite"))
                out = d / "work" / "out"
                for p in out.rglob("*") if out.is_dir() else []:
                    if p.is_file() and p.stat().st_size < 200 * 2**20:
                        z.write(p, "out/" + p.relative_to(out).as_posix())
            return buf.getvalue()
        data = await asyncio.to_thread(build)
        return web.Response(body=data, content_type="application/zip",
                            headers={"Content-Disposition": f'attachment; filename="sabha-desk-{jid}.zip"'})

    async def desk_rewards(request):
        """Every task's reward across all jobs, as JSONL: the training data for RL on the workers (sabha/deskgym.py)."""
        desk = hub_of(request).desk

        def collect() -> str:
            parts = []
            for jd in sorted(desk.home.iterdir()) if desk.home.is_dir() else []:
                p = jd / "rewards.jsonl"
                if p.exists():
                    parts.append(p.read_text("utf-8", errors="replace").strip())
            return "\n".join(x for x in parts if x) + "\n"
        return web.Response(text=await asyncio.to_thread(collect), content_type="application/x-ndjson")

    router.add_get("/api/drive", drive_list)
    router.add_post("/api/drive/upload", drive_upload)
    router.add_post("/api/drive/sync", drive_sync)
    router.add_get("/api/drive/file/{name}", drive_file)
    router.add_post("/api/drive/file/{name}/ingest", drive_reingest)
    router.add_delete("/api/drive/file/{name}", drive_delete)
    router.add_get("/api/drive/table/{table}", drive_table)
    desk_guide.routes(router, hub_of, body_of)
    router.add_get("/api/desk", desk_list)
    router.add_post("/api/desk/jobs", desk_create)
    router.add_get("/api/desk/rewards", desk_rewards)

    # ---------- exams: every model answers the same checkable questions about the drive's tables (sabha/deskgym.py)
    import json as _json
    import time as _time

    from . import deskgym
    from .util import new_id

    def exams_dir(request) -> Path:
        d = Path(hub_of(request).cfg.data_dir) / "desk" / "exams"
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def exam_start(request):
        b = await body_of(request)
        hub = hub_of(request)
        roles = [str(r) for r in (b.get("models") or ["deep", "reader"])][:6]
        rec = {"id": new_id("ex"), "created": _time.time(), "status": "running", "n": max(1, min(int(b.get("n") or 20), 200)),
               "seed": int(b.get("seed") or 0), "think": bool(b.get("think")), "tables": b.get("tables") or None, "error": "",
               "models": {r: {"status": "queued", "results": [], "done": 0} for r in roles}}
        d = exams_dir(request)

        def save(r):
            (d / f"{r['id']}.json").write_text(_json.dumps(r, ensure_ascii=False, default=str), "utf-8")
        save(rec)

        async def go():
            try:
                await deskgym.exam(hub, rec, save)
            except Exception as e:  # noqa: BLE001
                rec.update(status="failed", error=f"{type(e).__name__}: {e}")
                save(rec)
        asyncio.get_running_loop().create_task(go())
        return web.json_response({"id": rec["id"], "status": "running"}, status=201)

    async def exam_list(request):
        out = []
        for p in sorted(exams_dir(request).glob("ex_*.json"), reverse=True)[:30]:
            try:
                r = _json.loads(p.read_text("utf-8"))
            except ValueError:
                continue
            out.append({"id": r["id"], "created": r["created"], "status": r["status"], "n": r["n"],
                        "models": {k: {x: v.get(x) for x in ("status", "name", "done", "accuracy", "mean_reward", "ran")} for k, v in r["models"].items()}})
        return web.json_response({"exams": out})

    async def exam_get(request):
        p = exams_dir(request) / f"{request.match_info['id']}.json"
        if not p.exists() or not request.match_info["id"].startswith("ex_"):
            raise ApiError(404, "no such exam")
        return web.Response(text=p.read_text("utf-8"), content_type="application/json")

    router.add_post("/api/desk/exams", exam_start)
    router.add_get("/api/desk/exams", exam_list)
    router.add_get("/api/desk/exams/{id}", exam_get)
    router.add_get("/api/desk/jobs/{id}", desk_get)
    router.add_get("/api/desk/jobs/{id}/page", desk_page)
    router.add_post("/api/desk/jobs/{id}/stop", desk_stop)
    router.add_post("/api/desk/jobs/{id}/resume", desk_resume)
    router.add_post("/api/desk/jobs/{id}/note", desk_note)
    router.add_delete("/api/desk/jobs/{id}", desk_delete)
    router.add_get("/api/desk/jobs/{id}/file", desk_file)
    router.add_get("/api/desk/jobs/{id}/export", desk_export)
