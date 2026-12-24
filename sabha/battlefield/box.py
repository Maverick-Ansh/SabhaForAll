"""Sandboxed per-agent working folder & file diff tracker (Linux + Windows safe)."""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0
PATHS = "/opt/bw/bin:/opt/node/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SKIP = {".sakana", ".dsh", ".git", "node_modules", "__pycache__", ".venv", ".cache", ".pytest_cache", ".npm"}
LIMIT = 9000


class Box:
    """One agent's folder and (on Linux root) its own unprivileged user."""

    def __init__(self, slot: str, run: str, who: str, base_dir: Path | None = None):
        self.user = f"bw{slot}"
        homes = Path("/home") if ROOT else (base_dir or (Path.home() / ".sabha_battlefield" / "homes"))
        self.home = homes / self.user
        self.dir = self.home / run / who
        if ROOT:
            if subprocess.run(["id", self.user], capture_output=True).returncode:
                subprocess.run(["useradd", "-m", "-s", "/bin/bash", self.user], check=True, capture_output=True)
            os.chmod(self.home, 0o700)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.own()
        self.seen: dict[str, tuple] = {}
        self.left: list[int] = []

    def own(self):
        if ROOT:
            subprocess.run(
                ["chown", "-R", f"{self.user}:{self.user}", str(self.home / self.dir.relative_to(self.home).parts[0])],
                capture_output=True,
            )

    def put(self, files: dict[str, str]):
        for name, text in files.items():
            if text is None:
                continue
            p = self.dir / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        self.own()

    def env(self, extra: dict | None = None) -> dict:
        if os.name == "nt":
            e = dict(os.environ)
            e.update({"PYTHONUNBUFFERED": "1", "PWD": str(self.dir)})
        else:
            e = {
                "HOME": str(self.home),
                "USER": self.user,
                "PATH": PATHS,
                "LANG": "C.UTF-8",
                "TERM": "dumb",
                "PYTHONUNBUFFERED": "1",
                "PIP_ROOT_USER_ACTION": "ignore",
                "PWD": str(self.dir),
            }
        e.update(extra or {})
        return e

    def argv(self, args: list[str]) -> list[str]:
        if not ROOT:
            return args
        return ["setpriv", "--reuid", self.user, "--regid", self.user, "--init-groups", "--", *args]

    async def spawn(self, args: list[str], env: dict | None = None, stdin=None):
        kw = {"start_new_session": True} if os.name == "posix" else {}
        return await asyncio.create_subprocess_exec(
            *self.argv(args),
            cwd=str(self.dir),
            env=self.env(env),
            stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=32 << 20,
            **kw,
        )

    async def sh(self, cmd: str, timeout: float = 120, env: dict | None = None) -> dict:
        t = time.time()
        shell_args = ["bash", "-c", cmd] if shutil.which("bash") else (
            ["powershell", "-NoProfile", "-Command", cmd] if os.name == "nt" else ["/bin/sh", "-c", cmd]
        )
        p = await self.spawn(shell_args, env)
        out, note = b"", ""
        try:
            async def pump():
                nonlocal out
                while chunk := await p.stdout.read(65536):
                    if len(out) < 2 << 20:
                        out += chunk

            reading = asyncio.create_task(pump())
            try:
                code = await asyncio.wait_for(p.wait(), timeout)
                await asyncio.wait({reading}, timeout=1)
            finally:
                reading.cancel()
            if p.pid:
                self.left.append(p.pid)
        except asyncio.TimeoutError:
            kill(p)
            code, note = 124, f"\n[stopped after {int(timeout)} seconds]"
        except asyncio.CancelledError:
            kill(p)
            raise
        text = out.decode("utf-8", "replace") + note
        if len(text) > LIMIT:
            cut = len(text) - LIMIT
            text = text[: LIMIT * 2 // 3] + f"\n[... {cut} characters left out ...]\n" + text[-LIMIT // 3 :]
        return {"out": text.rstrip("\n"), "code": code, "ms": int((time.time() - t) * 1000)}

    def changes(self) -> list[dict]:
        now, out = {}, []
        n = 0
        for base, dirs, files in os.walk(self.dir):
            dirs[:] = [d for d in dirs if d not in SKIP]
            for f in files:
                n += 1
                if n > 400:
                    break
                p = Path(base) / f
                rel = p.relative_to(self.dir).as_posix()
                try:
                    st = p.lstat()
                except OSError:
                    continue
                if p.is_symlink():
                    continue
                old = self.seen.get(rel)
                if old and old[0] == (st.st_mtime_ns, st.st_size):
                    now[rel] = old
                    continue
                text = None
                if st.st_size <= 120_000:
                    try:
                        raw = p.read_bytes()
                        text = None if b"\0" in raw else raw.decode("utf-8", "replace")
                    except OSError:
                        pass
                sha = hashlib.sha1((text or str(st.st_size)).encode()).hexdigest()
                now[rel] = ((st.st_mtime_ns, st.st_size), sha, text)
                if old and old[1] == sha:
                    continue
                out.append(self._event(rel, "edit" if old else "new", old[2] if old else "", text, st.st_size))
        for rel in self.seen.keys() - now.keys():
            out.append({"path": rel, "op": "gone"})
        self.seen = now
        return out

    @staticmethod
    def _event(rel, op, old, new, size):
        if new is None:
            return {"path": rel, "op": op, "size": size}
        a, b = (old or "").splitlines(), new.splitlines()
        marks, dels = [], 0
        for tag, i1, i2, j1, j2 in (
            difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
            if len(a) * len(b) < 4_000_000
            else [("replace", 0, len(a), 0, len(b))]
        ):
            if tag != "equal":
                dels += i2 - i1
                if j2 > j1:
                    marks.append([j1, j2])
        return {
            "path": rel,
            "op": op,
            "size": size,
            "text": new[:60_000],
            "marks": marks,
            "add": sum(e - s for s, e in marks),
            "del": dels,
        }

    def sweep(self) -> int:
        n, groups = 0, {str(g) for g in self.left}
        self.left.clear()
        if not ROOT or not groups:
            return 0
        import pwd

        uid = pwd.getpwnam(self.user).pw_uid
        for d in Path("/proc").glob("[0-9]*"):
            try:
                if d.stat().st_uid == uid and (d / "stat").read_text().rpartition(")")[2].split()[2] in groups:
                    os.kill(int(d.name), signal.SIGKILL)
                    n += 1
            except (OSError, IndexError):
                continue
        return n

    def remove(self):
        shutil.rmtree(self.dir.parent, ignore_errors=True)


def kill(p):
    try:
        if os.name == "posix":
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except (ProcessLookupError, PermissionError, AttributeError, OSError):
        try:
            p.kill()
        except Exception:
            pass
