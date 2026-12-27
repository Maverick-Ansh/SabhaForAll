"""Code Codex GitHub intake: list a repository's files, then fetch only the files the reader picks.

Listing uses a shallow clone that leaves out every file over 400 KB (`git clone --depth 1
--filter=blob:limit=400k --no-checkout`): one pack with the tree and the text a reader could pick, no history,
no weights or media. Sizes come from the local objects (`cat-file --batch-all-objects`), so nothing is fetched
twice, and no GitHub API quota is spent (a Kaggle box shares its address with many users, so the
60-calls-an-hour anonymous API quota is often gone). Picked files are then checked out from what is already
on disk. (A fully blobless clone looks cheaper but is a trap: asking it for sizes, `ls-tree -l`, downloads
every file one request at a time.)

Without git, or when the clone fails, the GitHub REST tree API plus raw.githubusercontent.com do the same job.
A private repository works when the reader has saved a GitHub token in their profile; the token is only tried
after the anonymous attempt fails, is passed to git through the environment (never the command line or
.git/config), and never appears in a message.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from .codex_extract import _extract_ipynb, _finalize_cells
from .util import ApiError

log = logging.getLogger("sabha.codex.repo")

MAX_FILE_BYTES = 500_000        # bigger single source files are listed but skipped (minified/generated bundles)
MAX_NOTEBOOK_BYTES = 12_000_000 # Jupyter notebooks (.ipynb) routinely exceed 500 KB due to markdown/outputs/plots
MAX_LIST = 150_000              # files listed at most (massive monorepos supported)
MAX_PICK_FILES = 5_000
MAX_TOTAL_LINES = 1_500_000     # up to 1.5M lines in one analysis (auto-tiered above 25k LOC)
MAX_EXPLAIN_LINES = 100_000     # line-by-line share of it (any other file can be explained on demand)
SUGGEST_LINES = 8_000
SUGGEST_FILES = 48
CACHE_SECONDS = 1800

URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9][\w.-]*)/([\w.-]+?)(?:\.git)?"
    r"(?:/(tree|blob)/([^/]+)(?:/(.*?))?)?/*$", re.I)
SHORT_RE = re.compile(r"^([A-Za-z0-9][\w.-]*)/([\w.-]+?)(?:\.git)?$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

CODE_EXT = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".vue": "vue", ".svelte": "svelte",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss", ".sass": "scss", ".less": "css",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".cu": "cuda", ".cuh": "cuda", ".rs": "rust", ".go": "go", ".java": "java", ".kt": "kotlin",
    ".kts": "kotlin", ".scala": "scala", ".swift": "swift", ".m": "objc", ".mm": "objc", ".cs": "csharp",
    ".rb": "ruby", ".php": "php", ".lua": "lua", ".r": "r", ".jl": "julia", ".dart": "dart",
    ".ex": "elixir", ".exs": "elixir", ".erl": "erlang", ".hs": "haskell", ".ml": "ocaml", ".clj": "clojure",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ps1": "powershell", ".sql": "sql", ".proto": "proto",
    ".v": "verilog", ".sv": "verilog", ".svh": "verilog", ".vh": "verilog", ".vhd": "vhdl", ".vhdl": "vhdl",
    ".tcl": "tcl", ".zig": "zig", ".nim": "nim", ".sol": "solidity", ".glsl": "glsl", ".wgsl": "wgsl",
    ".triton": "python", ".mojo": "mojo", ".nix": "nix", ".mk": "make", ".asm": "asm", ".s": "asm", ".S": "asm",
    ".ld": "c", ".dts": "c", ".dtsi": "c", ".graphql": "graphql", ".gql": "graphql", ".prisma": "prisma",
    ".tf": "hcl", ".hcl": "hcl", ".bat": "batch", ".cmd": "batch", ".fish": "bash", ".awk": "awk", ".sed": "bash",
    ".p4": "c",
}
CONFIG_EXT = {".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".ini": "ini",
              ".cfg": "ini", ".conf": "ini", ".gradle": "gradle", ".cmake": "cmake", ".xml": "xml",
              ".env": "ini", ".properties": "ini"}
DOC_EXT = {".md": "markdown", ".rst": "rst", ".txt": "text", ".adoc": "text", ".tex": "latex", ".bib": "bibtex"}
NAMED = {"Makefile": "make", "makefile": "make", "GNUmakefile": "make", "Dockerfile": "docker",
         "CMakeLists.txt": "cmake", "Justfile": "make", "Procfile": "text", "Rakefile": "ruby",
         "Gemfile": "ruby", "BUILD": "bazel", "WORKSPACE": "bazel", "BUILD.bazel": "bazel"}
BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".icns", ".svg", ".pdf", ".zip", ".gz", ".tgz",
    ".tar", ".xz", ".bz2", ".7z", ".rar", ".whl", ".egg", ".so", ".dll", ".dylib", ".exe", ".bin", ".o", ".a",
    ".lib", ".obj", ".class", ".jar", ".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".gguf", ".npy", ".npz",
    ".pkl", ".pickle", ".parquet", ".arrow", ".feather", ".h5", ".hdf5", ".tflite", ".mp3", ".mp4", ".wav",
    ".flac", ".ogg", ".mov", ".avi", ".webm", ".ttf", ".otf", ".woff", ".woff2", ".eot", ".psd", ".sketch",
    ".fig", ".db", ".sqlite", ".sqlite3", ".mat", ".xlsx", ".xls", ".docx", ".pptx", ".apk", ".aab", ".ipa",
    ".keystore", ".jks", ".p12", ".pem", ".der", ".crt", ".key",
}
VENDOR_DIRS = {
    "node_modules", "vendor", "vendors", "third_party", "thirdparty", "3rdparty", "external", "externals",
    "dist", "build", "out", "__pycache__", "site-packages", ".venv", "venv", ".tox", ".next", ".nuxt",
    "target", "coverage", ".idea", ".vscode", "_build", "bower_components", "Pods", ".gradle", ".cache",
    "deps", ".yarn", "generated", "gen",
}
LOCK_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Cargo.lock", "uv.lock",
              "Pipfile.lock", "go.sum", "composer.lock", "Gemfile.lock", "bun.lockb", "flake.lock"}
TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec|specs|testing|e2e)(/|$)|(^|/)test_[^/]*$|(^|/)conftest\.py$"
                     r"|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$", re.I)
GEN_RE = re.compile(r"\.min\.(js|css)$|\.pb\.go$|_pb2(_grpc)?\.py$|\.generated\.|\.d\.ts$|\.map$|\.bundle\.js$", re.I)
ENTRY = {"main", "app", "server", "cli", "index", "model", "models", "train", "run", "core", "engine",
         "agent", "api", "router", "routes", "handler", "handlers", "manager", "pipeline", "worker", "lib"}


class RepoError(Exception):
    pass


def parse_github(text: str) -> dict:
    """owner/repo, https://github.com/owner/repo(.git), .../tree/<ref>/<dir>, .../blob/<ref>/<file>."""
    s = (text or "").strip().split("#", 1)[0].split("?", 1)[0].strip()
    m = URL_RE.match(s)
    if m:
        owner, repo, kind, ref, path = m.groups()
    else:
        m = SHORT_RE.match(s)
        if not m:
            raise ApiError(400, "Paste a GitHub link, like https://github.com/owner/repo")
        owner, repo = m.groups()
        kind = ref = path = None
    return {"owner": owner, "repo": repo, "ref": ref or "", "path": (path or "").strip("/"), "kind": (kind or "").lower()}


def classify(path: str, size: int) -> dict:
    p = PurePosixPath(path)
    name, ext = p.name, p.suffix.lower()
    dirs = {d.lower() for d in p.parts[:-1]}
    lang = NAMED.get(name) or CODE_EXT.get(ext) or CONFIG_EXT.get(ext) or DOC_EXT.get(ext) or ""
    if ext in BINARY_EXT:
        kind = "binary"
    elif name in LOCK_NAMES or GEN_RE.search(path) or dirs & VENDOR_DIRS:
        kind = "vendor"
    elif ext == ".ipynb":
        kind, lang = "notebook", "python"
    elif ext in CODE_EXT or name in NAMED:
        kind = "test" if TEST_RE.search(path) else "source"
    elif ext in CONFIG_EXT:
        kind = "config"
    elif ext in DOC_EXT or name.upper().startswith(("README", "LICENSE", "CHANGELOG", "CONTRIBUTING", "NOTICE")):
        kind, lang = "docs", lang or "text"
    else:
        kind = "other"
    why = ""
    size_limit = MAX_NOTEBOOK_BYTES if kind == "notebook" else MAX_FILE_BYTES
    if kind == "binary":
        why = "not text"
    elif size > size_limit:
        why = f"too big ({size // 1000} KB)"
    elif size == 0:
        why = "empty"
    return {"path": path, "size": size, "lang": lang, "kind": kind,
            "est_lines": max(1, round(size / (48 if kind == "notebook" else 34))) if size else 0,
            "ok": not why, "why": why}


def suggest(files: list[dict], budget: int = SUGGEST_LINES, cap: int = SUGGEST_FILES) -> list[str]:
    """A sensible first selection: the substantial source files, shallow ones and entry points first."""
    def score(f: dict) -> float:
        p = PurePosixPath(f["path"])
        stem = p.stem.lower()
        s = -1.4 * (len(p.parts) - 1)
        if stem in ENTRY:
            s += 3
        if stem == "__init__":
            s -= 4 if f["size"] < 1500 else 1
        if stem in ("setup", "conftest", "noxfile", "version", "_version", "__main__"):
            s -= 2
        return s + min(3.0, f["size"] / 7000)

    cands = [
        f for f in files
        if f["ok"] and f["kind"] in ("source", "notebook")
        and 120 <= f["size"] <= (1_500_000 if f["kind"] == "notebook" else 120_000)
        and f["lang"] not in ("css", "scss", "html")
    ]
    picked, total = [], 0
    for f in sorted(cands, key=score, reverse=True):
        if len(picked) >= cap:
            break
        if picked and total + f["est_lines"] > budget:
            continue
        picked.append(f["path"])
        total += f["est_lines"]
    return sorted(picked)


def _rmtree(path: Path) -> None:
    if not path.exists():
        return
    def _onerr(fn, p, _exc):
        try:
            os.chmod(p, 0o700)
            fn(p)
        except Exception:
            pass
    shutil.rmtree(path, onerror=_onerr)


def _git_env(token: str = "") -> dict:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1", "GCM_INTERACTIVE": "never"}
    env.pop("GIT_ASKPASS", None)
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})
    return env


def _git(args: list[str], env: dict, timeout: int = 180, cwd: str | None = None) -> tuple[int, str, str]:
    try:
        p = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise RepoError("git is not installed") from None
    except subprocess.TimeoutExpired:
        raise RepoError(f"git took longer than {timeout} s") from None
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


def _plain_git_error(err: str) -> str:
    e = err.lower()
    if "not found" in e or "could not read username" in e or "authentication failed" in e or "403" in e:
        return ("GitHub did not find this repository. If it is private, save a GitHub token in your profile "
                "(Crew, then your face, then Keys).")
    if "remote branch" in e and "not found" in e:
        return "That branch or tag does not exist in this repository."
    if "could not resolve host" in e or "unable to access" in e:
        return "The box could not reach GitHub. Check its internet connection."
    return (err.strip().splitlines() or ["git failed"])[-1][:300]


class RepoCache:
    """Scans (listings) and the shallow clones behind them, kept for half an hour."""

    def __init__(self, root: Path, token_of=lambda: ""):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.token_of = token_of
        self.scans: dict[str, dict] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------ listing

    def _resolve_ref(self, spec: dict) -> dict:
        """A /tree/ or /blob/ link does not say where the branch name ends: in /tree/feat/codex/web the branch may be
        'feat' or 'feat/codex'. Ask the repository for its branch and tag names and take the longest that fits."""
        ref, path = spec["ref"], spec["path"]
        if not ref or not path or SHA_RE.match(ref) or spec["kind"] not in ("tree", "blob"):
            return spec
        url = f"https://github.com/{spec['owner']}/{spec['repo']}.git"
        rc, out, _ = _git(["ls-remote", "--heads", "--tags", url], _git_env(), timeout=40)
        if rc != 0 and self.token_of():
            rc, out, _ = _git(["ls-remote", "--heads", "--tags", url], _git_env(self.token_of()), timeout=40)
        if rc != 0:
            return spec
        names = set()
        for line in out.splitlines():
            name = line.partition("\t")[2]
            for pre in ("refs/heads/", "refs/tags/"):
                if name.startswith(pre):
                    names.add(name[len(pre):].removesuffix("^{}"))
        joined = f"{ref}/{path}"
        fits = [n for n in names if joined == n or joined.startswith(n + "/")]
        if not fits:
            return spec
        best = max(fits, key=len)
        return {**spec, "ref": best, "path": joined[len(best) + 1:]}

    async def scan(self, url: str) -> dict:
        spec = parse_github(url)
        if spec["path"]:
            try:
                spec = await asyncio.to_thread(self._resolve_ref, spec)
            except RepoError:
                pass   # keep the plain reading; the clone below reports any real problem
        key = f"{spec['owner'].lower()}/{spec['repo'].lower()}@{spec['ref']}"
        sid = "rs_" + hashlib.sha1(f"{key}/{spec['path']}".encode()).hexdigest()[:12]
        lock = self.locks.setdefault(sid, asyncio.Lock())
        async with lock:
            old = self.scans.get(sid)
            if old and time.time() - old["ts"] < CACHE_SECONDS:
                return self.public(old)
            t0 = time.time()
            try:
                rec = await asyncio.to_thread(self._scan_git, spec, sid)
            except RepoError as e:
                log.info("git listing failed for %s (%s), trying the GitHub API", key, e)
                try:
                    rec = await asyncio.to_thread(self._scan_api, spec, sid)
                except RepoError as e2:
                    raise ApiError(400, str(e2) if "GitHub" in str(e2) else str(e)) from None
            rec["seconds"] = round(time.time() - t0, 1)
            self.scans[sid] = rec
            return self.public(rec)

    def public(self, rec: dict) -> dict:
        return {k: v for k, v in rec.items() if k not in ("dir", "treeish")}

    def get(self, sid: str) -> dict:
        rec = self.scans.get(sid)
        if not rec:
            raise ApiError(404, "this file list has expired; open the repository again")
        return rec

    def _finish(self, spec: dict, sid: str, entries: list[tuple[str, int]], **extra) -> dict:
        prefix = spec["path"] if spec["kind"] == "tree" else ""
        blob = spec["path"] if spec["kind"] == "blob" else ""
        files = []
        for path, size in entries:
            if prefix and not (path == prefix or path.startswith(prefix + "/")):
                continue
            files.append(classify(path, size))
        files.sort(key=lambda f: f["path"].lower())
        truncated = len(files) > MAX_LIST
        files = files[:MAX_LIST]
        readme = next((f["path"] for f in files if PurePosixPath(f["path"]).name.lower().startswith("readme")
                       and "/" not in f["path"][len(prefix) + 1 if prefix else 0:]), "")
        if not readme:
            readme = next((p for p, _ in entries if p.lower() in ("readme.md", "readme.rst", "readme.txt", "readme")), "")
        sugg = suggest(files)
        lines_pick = []
        if blob and any(f["path"] == blob and f["ok"] for f in files):
            lines_pick = [blob]
            if blob not in sugg:
                sugg = sorted(sugg + [blob])
        return {
            "id": sid, "owner": spec["owner"], "repo": spec["repo"], "ref": extra.pop("ref"),
            "sha": extra.pop("sha"), "prefix": prefix, "url": f"https://github.com/{spec['owner']}/{spec['repo']}",
            "files": files, "suggested": sugg, "suggested_lines": lines_pick, "readme": readme,
            "truncated": truncated, "total_files": len(entries), "ts": time.time(), **extra,
        }

    def _scan_git(self, spec: dict, sid: str) -> dict:
        dest = self.root / sid
        url = f"https://github.com/{spec['owner']}/{spec['repo']}.git"
        ref = spec["ref"]
        is_sha = bool(SHA_RE.match(ref))
        token = ""
        if dest.exists():
            _rmtree(dest)
        args = ["clone", "--depth", "1", f"--filter=blob:limit={MAX_FILE_BYTES}", "--no-checkout", "--single-branch"]
        if ref and not is_sha:
            args += ["--branch", ref]
        rc, _, err = _git([*args, url, str(dest)], _git_env())
        if rc != 0 and self.token_of():
            token = self.token_of()
            _rmtree(dest)
            rc, _, err = _git([*args, url, str(dest)], _git_env(token))
        if rc != 0:
            _rmtree(dest)
            raise RepoError(_plain_git_error(err))
        env = _git_env(token)
        treeish = "HEAD"
        if is_sha:
            rc, _, err = _git(["fetch", "--depth", "1", f"--filter=blob:limit={MAX_FILE_BYTES}", "origin", ref], env, cwd=str(dest))
            if rc != 0:
                raise RepoError("That commit was not found in this repository.")
            treeish = "FETCH_HEAD"
        rc, out, err = _git(["-c", "core.quotepath=off", "ls-tree", "-r", "--full-tree", treeish], env, cwd=str(dest))
        if rc != 0:
            raise RepoError(_plain_git_error(err))
        # sizes of the objects on disk only: a blob left out by the filter is over the limit, and asking git for
        # its size would download it
        _, objs, _ = _git(["cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
                          env, cwd=str(dest))
        size_of = {}
        for line in objs.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1] == "blob":
                size_of[parts[0]] = int(parts[2])
        entries = []
        for line in out.splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if len(parts) < 3 or parts[1] != "blob" or parts[0] == "120000":
                continue
            oid = parts[2]
            # Blobs omitted by --filter=blob:limit=MAX_FILE_BYTES: for .ipynb notebooks, keep them selectable
            # (git checkout lazily fetches the blob on demand when picked, up to MAX_NOTEBOOK_BYTES).
            default_sz = (MAX_FILE_BYTES + 1) if path.lower().endswith(".ipynb") else (MAX_FILE_BYTES + 1)
            entries.append((path, size_of.get(oid, default_sz)))
        sha = _git(["rev-parse", treeish], env, cwd=str(dest))[1].strip()
        branch = ref or _git(["rev-parse", "--abbrev-ref", "HEAD"], env, cwd=str(dest))[1].strip()
        return self._finish(spec, sid, entries, ref=branch, sha=sha, method="git", dir=str(dest),
                            treeish=treeish, private=bool(token))

    def _api(self, url: str, token: str = "") -> dict:
        hdrs = {"Accept": "application/vnd.github+json", "User-Agent": "sabha-codex"}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise RepoError("GitHub did not find this repository. If it is private, save a GitHub token "
                                "in your profile.") from None
            if e.code in (403, 429):
                raise RepoError("GitHub is rate limiting this box right now. Try again in a few minutes, "
                                "or save a GitHub token in your profile.") from None
            raise RepoError(f"GitHub answered {e.code}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise RepoError(f"The box could not reach GitHub ({e})") from None

    def _scan_api(self, spec: dict, sid: str) -> dict:
        base = f"https://api.github.com/repos/{spec['owner']}/{spec['repo']}"
        token = ""
        try:
            info = self._api(base)
        except RepoError:
            token = self.token_of()
            if not token:
                raise
            info = self._api(base, token)
        ref = spec["ref"] or info.get("default_branch") or "main"
        tree = self._api(f"{base}/git/trees/{urllib.parse.quote(ref, safe='')}?recursive=1", token)
        entries = [(t["path"], int(t.get("size") or 0)) for t in tree.get("tree") or [] if t.get("type") == "blob"]
        return self._finish(spec, sid, entries, ref=ref, sha=tree.get("sha") or ref, method="api", dir=None,
                            treeish=None, private=bool(info.get("private")), api_truncated=bool(tree.get("truncated")))

    # ------------------------------------------------------------ fetching

    async def fetch(self, rec: dict, paths: list[str]) -> dict[str, str]:
        """Text of each path (files that turn out binary are left out)."""
        if rec.get("method") == "git" and rec.get("dir") and Path(rec["dir"]).is_dir():
            try:
                return await asyncio.to_thread(self._fetch_git, rec, paths)
            except RepoError as e:
                log.info("git checkout failed (%s), fetching from raw.githubusercontent.com", e)
        return await asyncio.to_thread(self._fetch_raw, rec, paths)

    def _fetch_git(self, rec: dict, paths: list[str]) -> dict[str, str]:
        dest = Path(rec["dir"])
        env = _git_env(self.token_of() if rec.get("private") else "")
        treeish = rec.get("treeish") or "HEAD"
        out: dict[str, str] = {}
        # Read blobs straight from git's object store via `cat-file --batch`:
        # never materializes working-tree directories (avoids Windows/case/dir collisions) and transparently
        # lazy-fetches promisor blobs (e.g. >500 KB .ipynb notebooks) on demand.
        for i in range(0, len(paths), 150):
            batch = paths[i:i + 150]
            spec_bytes = "".join(f"{treeish}:{p}\n" for p in batch).encode("utf-8")
            try:
                proc = subprocess.run(
                    ["git", "-c", "core.quotepath=off", "cat-file", "--batch"],
                    cwd=str(dest), env=env, input=spec_bytes,
                    capture_output=True, timeout=300,
                )
            except FileNotFoundError:
                raise RepoError("git is not installed") from None
            except subprocess.TimeoutExpired:
                raise RepoError("git cat-file timed out") from None
            if proc.returncode != 0:
                raise RepoError(_plain_git_error(proc.stderr.decode("utf-8", "replace")))
            buf = proc.stdout
            pos = 0
            n = len(buf)
            for p in batch:
                nl = buf.find(b"\n", pos)
                if nl < 0:
                    break
                hdr = buf[pos:nl].decode("utf-8", "replace").strip()
                pos = nl + 1
                if hdr.endswith(" missing") or hdr.endswith(" ambiguous"):
                    continue
                parts = hdr.split()
                if len(parts) < 3 or parts[1] != "blob":
                    continue
                sz = int(parts[2])
                data = buf[pos:pos + sz]
                pos += sz
                if pos < n and buf[pos:pos + 1] == b"\n":
                    pos += 1
                is_nb = p.lower().endswith(".ipynb")
                if sz > (MAX_NOTEBOOK_BYTES if is_nb else MAX_FILE_BYTES * 2):
                    continue
                text = _decode(data, is_notebook=is_nb)
                if text is not None:
                    out[p] = text
        return out

    def _fetch_raw(self, rec: dict, paths: list[str]) -> dict[str, str]:
        token = self.token_of() if rec.get("private") else ""

        def one(p: str):
            url = (f"https://raw.githubusercontent.com/{rec['owner']}/{rec['repo']}/{rec['sha']}/"
                   + urllib.parse.quote(p))
            hdrs = {"User-Agent": "sabha-codex"}
            if token:
                hdrs["Authorization"] = f"token {token}"
            is_nb = p.lower().endswith(".ipynb")
            limit = MAX_NOTEBOOK_BYTES if is_nb else MAX_FILE_BYTES
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=60 if is_nb else 40) as r:
                    return p, _decode(r.read(limit + 1), is_notebook=is_nb)
            except Exception as e:  # one unreachable file should not sink the rest
                log.info("raw fetch failed for %s: %s", p, e)
                return p, None

        with ThreadPoolExecutor(16) as ex:
            return {p: t for p, t in ex.map(one, paths) if t is not None}

    # ------------------------------------------------------------ the document Codex analyses

    async def build_doc(self, rec: dict, picks: list[dict]) -> dict:
        by_path = {f["path"]: f for f in rec["files"]}
        chosen: list[tuple[str, str]] = []
        for p in picks:
            path, mode = str(p.get("path") or ""), str(p.get("mode") or "")
            f = by_path.get(path)
            if mode not in ("lines", "map", "view") or not f:
                continue
            if not f["ok"]:
                raise ApiError(400, f"{path} cannot be read here: {f['why']}")
            chosen.append((path, mode))
        if not chosen:
            raise ApiError(400, "pick at least one file")
        if len(chosen) > MAX_PICK_FILES:
            raise ApiError(400, f"pick at most {MAX_PICK_FILES} files at once")
        want = [p for p, _ in chosen]
        readme = rec.get("readme") or ""
        texts = await self.fetch(rec, want + ([readme] if readme and readme not in want else []))
        raw_cells: list[dict] = []
        meta: list[tuple[str, bool, bool]] = []
        files_meta = []
        skipped_files = []
        for path, mode in chosen:
            text = texts.get(path)
            if text is None:
                skipped_files.append(path)
                continue
            explain = mode == "lines"
            want_map = mode != "view"
            if path.lower().endswith(".ipynb"):
                cells = _notebook_cells(rec, path, text)
            else:
                cells = [{"cell_type": "code", "label": path, "cell_id": path, "hint_title": PurePosixPath(path).name,
                          "language": by_path[path]["lang"] or "text", "page_start": 1, "page_end": 1,
                          "code": text.splitlines() or [""], "output": []}]
            files_meta.append({"path": path, "mode": mode, "lang": by_path[path]["lang"], "cells": []})
            for c in cells:
                raw_cells.append(c)
                is_md = c.get("cell_type") == "markdown"
                meta.append((path, explain and not is_md, want_map and not is_md))
        if not raw_cells:
            raise ApiError(400, "none of the picked files could be read as text")
        cells, stats = _finalize_cells(raw_cells)
        explain_lines = 0
        map_cells = 0
        fm = {f["path"]: f for f in files_meta}
        for c, (path, explain, want_map) in zip(cells, meta):
            c["path"] = path
            c["explain"] = explain
            c["map"] = want_map
            fm[path]["cells"].append(c["index"])
            n = sum(1 for ln in c["lines"] if ln["text"].strip())
            fm[path]["lines"] = fm[path].get("lines", 0) + len(c["lines"])
            if explain:
                explain_lines += n
            if want_map:
                map_cells += 1
        if stats["total_lines"] > MAX_TOTAL_LINES:
            raise ApiError(400, f"that is {stats['total_lines']:,} lines; pick at most {MAX_TOTAL_LINES:,} at once")
        if explain_lines > MAX_EXPLAIN_LINES:
            raise ApiError(400, f"{explain_lines:,} lines are set to line by line; keep it under "
                                f"{MAX_EXPLAIN_LINES:,} and set the rest to Overview")
        stats["explain_lines"] = explain_lines
        stats["map_cells"] = map_cells
        stats["files"] = len(files_meta)
        stats["skipped_files"] = len(skipped_files)
        name = f"{rec['owner']}/{rec['repo']}"
        ctx = [f"GitHub repository {name} at {rec['sha'][:7]} ({rec['ref']}). {len(files_meta)} files picked "
               f"out of {rec['total_files']}."]
        if readme and texts.get(readme):
            ctx.append("README excerpt: " + " ".join(texts[readme].split())[:1600])
        # "karpathy/nanoGPT · model.py +3": the repo, and the file the reader cares about most (a line-by-line one)
        lead = next((f for f in files_meta if f.get("mode") == "lines"), files_meta[0] if files_meta else None)
        title = name + (f" · {PurePosixPath(lead['path']).name}" if lead else "") + (f" +{len(files_meta) - 1}" if len(files_meta) > 1 else "")
        return {
            "title": title,
            "source_type": "repo", "pages": 1, "doc_context": "\n".join(ctx), "stats": stats, "cells": cells,
            "repo": {"owner": rec["owner"], "repo": rec["repo"], "ref": rec["ref"], "sha": rec["sha"],
                     "url": rec["url"], "prefix": rec.get("prefix") or "", "files": files_meta,
                     "skipped_files": skipped_files},
        }


def _decode(data: bytes, *, is_notebook: bool = False) -> str | None:
    if b"\x00" in data[:8192]:
        return None
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    if is_notebook:
        return text
    lines = text.split("\n")
    if lines and max((len(x) for x in lines[:400]), default=0) > 6000 and len(lines) < 20:
        return None  # minified or generated: one huge line explains nothing
    return text


def _notebook_cells(rec: dict, path: str, text: str) -> list[dict]:
    tmp = Path(rec.get("dir") or Path.cwd()) / ".sabha_nb" / (hashlib.sha1(path.encode()).hexdigest()[:10] + ".ipynb")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(text, "utf-8")
    try:
        doc = _extract_ipynb(tmp)
    except Exception as e:
        raise ApiError(400, f"{path} is not a readable notebook ({e})") from None
    finally:
        tmp.unlink(missing_ok=True)
    out = []
    for c in doc.get("cells") or []:
        if c.get("cell_type") == "markdown":
            out.append({
                "cell_type": "markdown",
                "label": f"{path} · {c['label']}",
                "cell_id": f"{path}#md_{c['index']}",
                "hint_title": c.get("title") or c["label"],
                "language": "markdown",
                "page_start": 1,
                "page_end": 1,
                "code": [],
                "markdown": c.get("markdown") or "",
                "output": [],
                "rich_outputs": [],
            })
        else:
            out.append({
                "cell_type": "code",
                "execution_count": c.get("execution_count"),
                "label": f"{path} · {c['label']}",
                "cell_id": f"{path}#{c['index']}",
                "hint_title": c["title"],
                "language": c.get("language") or "python",
                "page_start": 1,
                "page_end": 1,
                "code": [ln["text"] for ln in c["lines"]],
                "output": (c.get("output") or "").splitlines(),
                "rich_outputs": c.get("rich_outputs") or [],
            })
    return out
