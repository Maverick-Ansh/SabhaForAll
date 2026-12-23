"""BattleField Storage & Cloud Sync.

- Persists runs under `<sabha_data>/battlefield/runs/<id>/`.
- Reuses Sabha's HF_TOKEN (env, hub.settings, or drive.sync.token()) to sync replays to
  a private Hugging Face dataset (`<hf_user>/sabha-battlefield`), and also hydrates any
  existing runs from legacy `<hf_user>/battleworld-replays` if present!
- Instant deletion (single, bulk, purge-analyzed, clear-finished) with tombstones so
  removed sessions never reappear after cloud sync.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Callable, Optional


class Store:
    def __init__(self, data: Path, token_fn: Optional[Callable[[], str]] = None):
        self.data = data
        self.runs_dir = data / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._token_fn = token_fn
        self.repo: Optional[str] = None
        self.error: Optional[str] = None
        self.api = None
        self.one = threading.Lock()
        self.graves = data / "deleted.txt"
        self.gone: set[str] = set(self.graves.read_text("utf-8").split()) if self.graves.exists() else set()
        self.jobs: set[asyncio.Task] = set()
        self.forgetting = False

    def token(self) -> str:
        if self._token_fn:
            try:
                t = (self._token_fn() or "").strip()
                if t:
                    return t
            except Exception:
                pass
        return (os.environ.get("HF_TOKEN") or "").strip()

    async def open(self):
        if not self.token():
            return
        try:
            await asyncio.to_thread(self._open)
        except Exception as e:
            self.error = f"{type(e).__name__}: {str(e)[:200]}"
            print("BattleField HF storage is off:", self.error, flush=True)

    def _open(self):
        tok = self.token()
        if not tok:
            return
        from huggingface_hub import HfApi, snapshot_download

        self.api = HfApi(token=tok)
        user = self.api.whoami()["name"]
        repo = f"{user}/sabha-battlefield"
        self.api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
        self._pull_metas(repo, tok, snapshot_download)
        # Also pull any legacy battleworld-replays so old runs appear seamlessly
        legacy = f"{user}/battleworld-replays"
        try:
            self._pull_metas(legacy, tok, snapshot_download)
        except Exception:
            pass
        self.repo = repo
        kept = {f.split("/")[1] for f in self.api.list_repo_files(repo, repo_type="dataset") if f.endswith("log.jsonl.gz")}
        for p in self.runs_dir.glob("*/log.jsonl"):
            meta_p = p.parent / "meta.json"
            if p.parent.name not in kept and p.parent.name not in self.gone and meta_p.exists():
                m = json.loads(meta_p.read_text("utf-8"))
                if m.get("status") != "running" and not m.get("seed"):
                    from .log import Log

                    self._save(Log.load(p.parent))
        try:
            self._forget()
        except Exception as e:
            print("BattleField could not delete from Hub:", e, flush=True)

    def _pull_metas(self, repo: str, tok: str, snapshot_download):
        src = Path(snapshot_download(repo, repo_type="dataset", token=tok, allow_patterns=["runs/*/meta.json", "runs/*/index.json"]))
        for m in src.glob("runs/*/meta.json"):
            rid = m.parent.name
            if rid in self.gone:
                continue
            dst = self.runs_dir / rid / "meta.json"
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(m, dst)
                idx = m.parent / "index.json"
                if idx.exists():
                    shutil.copyfile(idx, dst.parent / "index.json")

    async def follow(self, log, every: int = 90):
        sent = 0
        while log.meta["id"] not in self.gone:
            await asyncio.sleep(every)
            if len(log.lines) > sent:
                sent = len(log.lines)
                await self.save(log)

    async def save(self, log):
        if log.meta.get("seed"):
            return
        for wait in (0, 10, 60) if self.repo else ():
            await asyncio.sleep(wait)
            try:
                await asyncio.to_thread(self._save, log)
                self.error = None
                return
            except Exception as e:
                self.error = f"{type(e).__name__}: {str(e)[:200]}"

    def _save(self, log):
        from huggingface_hub import CommitOperationAdd as Add

        rid = log.meta["id"]
        with self.one:
            if rid in self.gone:
                return
            ops = [
                Add(f"runs/{rid}/log.jsonl.gz", log.pack()),
                Add(f"runs/{rid}/meta.json", json.dumps(log.meta, ensure_ascii=False).encode("utf-8")),
            ]
            if log.index_path.exists():
                ops.append(Add(f"runs/{rid}/index.json", log.index_path.read_bytes()))
            self.api.create_commit(self.repo, repo_type="dataset", commit_message=log.meta.get("title", rid)[:70], operations=ops)

    async def fetch(self, rid: str) -> bool:
        if not self.repo or rid in self.gone:
            return False
        tok = self.token()

        def go():
            from huggingface_hub import hf_hub_download

            for repo in (self.repo, f"{self.repo.split('/')[0]}/battleworld-replays"):
                try:
                    p = hf_hub_download(repo, f"runs/{rid}/log.jsonl.gz", repo_type="dataset", token=tok)
                    dst = self.runs_dir / rid / "log.jsonl.gz"
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(p, dst)
                    return True
                except Exception:
                    continue
            return False

        try:
            return await asyncio.to_thread(go)
        except Exception:
            return False

    def soon(self, coro):
        t = asyncio.create_task(coro)
        self.jobs.add(t)
        t.add_done_callback(self.jobs.discard)

    def delete(self, rid: str):
        self.gone.add(rid)
        with self.graves.open("a", encoding="utf-8") as f:
            f.write(rid + "\n")
        shutil.rmtree(self.runs_dir / rid, ignore_errors=True)
        if self.repo and not self.forgetting:
            self.forgetting = True
            self.soon(self._forget_soon())

    def delete_many(self, rids: list[str]) -> int:
        n = 0
        for rid in rids:
            self.gone.add(rid)
            shutil.rmtree(self.runs_dir / rid, ignore_errors=True)
            n += 1
        if rids:
            with self.graves.open("a", encoding="utf-8") as f:
                for rid in rids:
                    f.write(rid + "\n")
            if self.repo and not self.forgetting:
                self.forgetting = True
                self.soon(self._forget_soon())
        return n

    def disk_usage(self) -> dict:
        total = 0
        count = 0
        for d in self.runs_dir.iterdir():
            if not d.is_dir():
                continue
            count += 1
            for f in d.rglob("*"):
                if f.is_file():
                    try:
                        total += f.stat().st_size
                    except OSError:
                        pass
        return {"runs": count, "bytes": total, "mb": round(total / 1e6, 2), "repo": self.repo, "error": self.error}

    async def _forget_soon(self):
        why = ""
        for wait in (2, 5, 30, 120):
            await asyncio.sleep(wait)
            self.forgetting = False
            try:
                return await asyncio.to_thread(self._forget)
            except Exception as e:
                why = f"{type(e).__name__}: {str(e)[:200]}"
        self.error = "a deleted run is still on Hugging Face, " + why

    def _forget(self):
        from huggingface_hub import CommitOperationDelete as Del

        with self.one:
            kept = {f.split("/")[1] for f in self.api.list_repo_files(self.repo, repo_type="dataset") if f.startswith("runs/")}
            if left := sorted(self.gone & kept):
                self.api.create_commit(
                    self.repo,
                    repo_type="dataset",
                    commit_message=f"Forget {len(left)} deleted",
                    operations=[Del(f"runs/{rid}/", is_folder=True) for rid in left],
                )
