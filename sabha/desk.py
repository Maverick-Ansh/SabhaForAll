"""Desk: agents that keep working on the person's files for hours, and prove what they find.

A desk job (PROTOCOL.md section 24) is a goal, some drive files and a time budget. The hub runs it as a loop:

    orient    the hub scans every table itself (duplicates, empty columns: findings no model can get wrong),
              then the lead model reads a short data brief and writes the first tasks
    work      up to N worker agents (dsh, one mission per task, all in one shared workspace) run SQL over the
              tables, read the documents, write Python, build files under out/, and record each result with
              the `finding` command, which re-runs their query and keeps its real output as the proof
    verify    the hub re-runs every finding's query and checks that each number in the claim is in the result
              (files must exist and parse, quotes must be on the cited page). Score 0..1, verdict
              verified | partial | unverified. Every task's score goes to rewards.jsonl: a reward signal for
              training the agents later (RL), see sabha/deskgym.py
    plan      when the queue runs low the lead reads what is known and plans the next tasks: drill into an
              anomaly, reconcile two files, forecast, build a file. Tasks that only summarise are refused.
    report    the writer rewrites report.md from the verified findings after every wave

A note from the person becomes the next task. The job ends at its deadline or on stop (finish: let running tasks
end; now: stop them).

Files under <data>/desk/<job>/: job.json, tasks.json, findings.jsonl (written by the agents' finding command),
checks.json (the hub's verdicts), report.md, rewards.jsonl, work/ (the agents' shared workspace, outputs in out/).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import shutil
import sqlite3
import time
from pathlib import Path

from . import exchanges
from .desktools import sign
from .talk import ChatError, stream_chat, strip_think
from .util import ApiError, new_id, now

log = logging.getLogger("sabha.desk")

FINISHED = ("done", "failed", "stopped")
TICK_S = 4.0
BACKUP_S = 600  # copy running jobs (and the box status) to the HF dataset this often
# a job's own records that the cloud copy keeps (an agent job's, then a review's)
KEPT = ("report.md", "findings.jsonl", "checks.json", "tasks.json", "rewards.jsonl", "review.json", "review.xlsx")


def _snapshot(db: Path) -> bytes | None:
    """A consistent copy of a SQLite file even while it is being written (the backup API, not a file copy)."""
    if not db.exists():
        return None
    tmp = db.with_name(db.name + ".copy")
    src, dst = sqlite3.connect(db, timeout=10), sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    try:
        return tmp.read_bytes()
    finally:
        tmp.unlink(missing_ok=True)
MAX_TRIES = 2
NUDGE_S = 10 * 60  # a task with no finding after this long gets one interrupt: record now
TASK_MAX_S = 25 * 60  # then it is stopped
NUDGE = ("Time check from the hub: record what you have found so far NOW with `finding 'headline' --claim '...' --sql '...'` (single quotes), "
         "one finding per result, before anything else. Then finish the task in at most 5 more steps.")
WORKERS = [  # name, model role, hue, persona
    ("Ganit", "deep", "sky", "You are Ganit, a careful data analyst. You compute, you do not summarise. Every claim you make comes from a query you ran."),
    ("Lekha", "reader", "mint", "You are Lekha, an accountant's eye on data: totals must tie out, duplicates and odd values get caught. You compute, you do not summarise."),
    ("Parakh", "deep", "lilac", "You are Parakh, a tester: you check numbers a second way before you trust them, and you build clean files people can use."),
    ("Khoj", "reader", "coral", "You are Khoj, an investigator: when a number looks odd you dig one level deeper until you can say why."),
]
KINDS = ("analyze", "check", "drill", "build", "forecast", "reconcile", "answer")
SUMMARY_WORDS = re.compile(r"\b(summar|overview|review the|describe the|write a report|explore the data|understand the)\w*", re.I)

TASK_PROMPT = """You are working on a desk job: real analysis work on the person's files. Not a summary: compute, test, build.

GOAL OF THE JOB: {goal}

YOUR TASK ({tid}, {kind}): {title}
Why it matters: {why}
{how}
DATA (already loaded; run `data` for the list, `data TABLE` for one table's columns and value ranges):
{brief}
{known}
TOOLS (run them with your shell tool):
  data / data TABLE                           what is there: columns, types, nulls, min, max
  data TABLE --audit                         exact duplicate row count and missing cells by column, as JSON
  sql "SELECT ..."                            DuckDB SQL over every table. Quote names with spaces: "Net Amount".
                                              --out out/name.csv (or .xlsx/.parquet) saves the whole result
  docs search "words" / docs read FILE --page N   the documents
  python3                                     pandas, polars, duckdb, matplotlib; save files under out/
  finding 'headline' --claim '...' --sql '...'  RECORD a result. The tool re-runs the query and keeps its output as proof.
                                              Use SINGLE quotes: in double quotes the shell eats $ amounts ($2,027 -> ,027).

HOW TO WORK
1. Look at the columns you need (data TABLE). Then run the queries that answer the task. Aggregate in SQL: never print whole tables.
2. Check a number a second way when it is cheap (a total against the sum of its parts, a count against a distinct count).
3. Record a finding THE MOMENT a query gives you a number that answers part of the task: do not save them for the end
   (a run can be cut off, and what is not recorded is lost). 1 to 3 findings per task.
   Every number in --claim must appear in that --sql result. Use --kind
   anomaly | risk | data-quality | forecast | recommendation | artifact | answer when it fits, --impact high when it changes a decision.
4. If you build a file (cleaned table, pivot, chart), save it under out/ and record it: finding "..." --claim "..." --file out/x.csv
   Only the finding command records a finding: never write findings.jsonl yourself (the hub ignores hand-written ones).
5. Stop when the task is answered. End with one short paragraph: what you found, and the next thing worth checking.
{retry}"""

PLAN_SYSTEM = ("You lead a small team of data analysts working on a person's files. You plan concrete work. "
               "Reply with JSON only.")
PLAN_PROMPT = """GOAL: {goal}

DATA:
{brief}

WHAT WE KNOW (findings, with the hub's verdict):
{known}

TASKS DONE OR RUNNING:
{done}

NOTES FROM THE PERSON:
{notes}

WHAT THE ANALYSTS SUGGESTED NEXT:
{suggest}

Propose the next {n} tasks. Each task must DO work that ends in a number, a table, a test result or a file.
No summarising, no "explore the data", no "write a report". Kinds:
- analyze: compute a specific breakdown, trend or metric that bears on the goal
- check: test a rule the data should obey (totals tie out, no duplicates, no impossible values)
- drill: explain an anomaly or a top finding one level deeper
- build: produce a file the person can use (cleaned table, pivot, monthly summary, chart) under out/
- forecast: project a series forward with a stated simple method and its error on held-out periods
- reconcile: tie numbers across two tables, or between a document and a table
- answer: answer a question the person asked
Prefer tasks that build on what we know. Do not repeat a done task.
Reply with ONLY this JSON: {{"next": "one line: what matters most now and why", "tasks": [{{"title": "...", "kind": "analyze", "why": "...", "how": "tables, columns, method", "priority": 1}}]}}"""

ORIENT_PROMPT = """GOAL: {goal}

DATA:
{brief}

{health}

First, in 2 to 4 sentences, say what this data is and what would answer the goal (or, with no goal, what a sharp
analyst would want to know from it). Then propose the first {n} tasks. Each task must DO work that ends in a
number, a table, a test result or a file: analyze, check, drill, build, forecast, reconcile, answer.
No summarising, no "explore the data".
Reply with ONLY this JSON: {{"understanding": "...", "tasks": [{{"title": "...", "kind": "analyze", "why": "...", "how": "tables, columns, method", "priority": 1}}]}}"""

REPORT_PROMPT = """You write the living report of a data job for the person who asked. Plain, direct English.
Use ONLY the findings below; cite them by id like [F3a91c]. Lead with what is verified; mark the others "(not verified)".
Numbers exactly as given. No preamble.

GOAL: {goal}
WHAT THE DATA IS: {understanding}

FINDINGS:
{findings}

FILES THE AGENTS BUILT (in out/):
{files}

NOTES FROM THE PERSON:
{notes}

Write markdown with these sections:
## The answer so far
(2 to 5 sentences that answer the goal as well as the findings allow)
## What we found
(bullets, most important first, each with its numbers and [id])
## Files built
(bullets, or "None yet.")
## Data issues
(bullets, or "None found.")
## Next
(2 to 4 bullets: what the team should check next)"""


def _read(p: Path, default):
    try:
        return json.loads(p.read_text("utf-8"))
    except (OSError, ValueError):
        return default


def _write(p: Path, obj) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), "utf-8")
    tmp.replace(p)


def parse_json(text: str) -> dict:
    text = strip_think(text or "")
    i, j = text.find("{"), text.rfind("}")
    if 0 <= i < j:
        try:
            d = json.loads(text[i:j + 1])
            return d if isinstance(d, dict) else {}
        except ValueError:
            pass
    return {}


def words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", str(s).lower()) if len(w) > 2}


def similar(a: str, b: str) -> float:
    x, y = words(a), words(b)
    return len(x & y) / max(1, len(x | y))


# ---------------------------------------------------------------- verification

# not after a letter or "letter-" (ids like CC-100, Q3-2025 are not amounts); never ending in a comma ("100," in a list)
NUM = re.compile(r"(?<![A-Za-z0-9_])(?<![A-Za-z]-)[-−]?\$?₹?€?£?\(?\d(?:[\d,]*\d)?(?:\.\d+)?\)?\s?(?:%|percent|[kKmMbB](?:n|illion)?\b)?")
CHECK_VERSION = 2  # findings checked by an older verifier are checked again


def claim_numbers(text: str) -> list[tuple[float, bool, str]]:
    """(value, is_percent, raw) for each number in a claim, skipping years, ids like F3a91c and small ordinals."""
    out = []
    for m in NUM.finditer(text or ""):
        raw = m.group(0).strip()
        s = raw.replace("−", "-").replace(",", "").replace("$", "").replace("₹", "").replace("€", "").replace("£", "")
        neg = s.startswith("(") and s.endswith(")")
        s = s.strip("()").strip()
        pct = s.endswith("%") or s.endswith("percent")
        mult = 1.0
        s2 = re.sub(r"\s?(%|percent)$", "", s)
        mm = re.search(r"([kKmMbB])(?:n|illion)?$", s2)
        if mm:
            mult = {"k": 1e3, "m": 1e6, "b": 1e9}[mm.group(1).lower()]
            s2 = s2[:mm.start()].strip()
        try:
            v = float(s2) * mult * (-1 if neg else 1)
        except ValueError:
            continue
        if not pct and mult == 1 and float(v).is_integer() and (1900 <= v <= 2100 or 0 <= v <= 12):
            continue  # years, months, "top 5"
        out.append((v, pct, raw))
    return out


def grounded(value: float, pct: bool, cells: list[float], raw: str) -> bool:
    """A claimed number matches a result cell: equal after the claim's own rounding, or within 0.5 %."""
    decimals = len(raw.split(".")[1].rstrip("%kKmMbBn illion percent")) if "." in raw else 0
    cands = [value]
    if pct:
        cands.append(value / 100)
    for c in cells:
        for v in cands:
            if c == v:
                return True
            if abs(c - v) <= max(abs(v) * 0.005, 0.5 * 10 ** (-decimals)):
                return True
            if abs(round(c, decimals) - v) < 1e-9:
                return True
            if abs(v) >= 1000 and abs(c - v) <= abs(v) * 0.02 and re.search(r"[kKmMbB]", raw):
                return True  # "4.2M" for 4,213,977
    return False


def derived(cells: list[float], limit: int = 40) -> list[float]:
    """Numbers a claim may honestly compute from its own result: a/b as a share or percent, a+b, a-b.
    Seen on the box: "5 cost centers have 91% of errors" from a result holding the counts."""
    xs = [c for c in cells[:limit] if c]
    out = []
    for i, a in enumerate(xs):
        for j, b in enumerate(xs):
            if i == j:
                continue
            out += [a / b * 100, a / b, a - b]
            if i < j:
                out.append(a + b)
    return out


def grounded_derived(value: float, pct: bool, cells: list[float], raw: str) -> bool:
    """Strict match against derived numbers (no k/M leniency): only numbers with 2+ significant digits."""
    if len(re.sub(r"\D", "", raw).lstrip("0")) < 2:
        return False
    decimals = len(raw.split(".")[1].rstrip("%kKmMbBn illion percent")) if "." in raw else 0
    for c in derived(cells):
        if abs(c - value) <= max(abs(value) * 0.005, 0.5 * 10 ** (-decimals)):
            return True
    return False


def table_sizes() -> list[float]:
    """Row counts of the drive's tables: "0.4% of 1,004,000 rows" may cite the table's size."""
    try:
        from .desktools import catalog
        return [float(t.get("rows") or 0) for t in catalog().get("tables", []) if t.get("rows")]
    except Exception:  # noqa: BLE001
        return []


def numeric_cells(result: dict) -> list[float]:
    cells = []
    for r in result.get("rows", []):
        for v in r:
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                cells.append(float(v))
            elif isinstance(v, str):
                try:
                    cells.append(float(v.replace(",", "")))
                except ValueError:
                    pass
    return cells


def _norm_rows(result: dict) -> list:
    """Rows as a sorted list: a query without ORDER BY may return the same rows in another order."""
    def n(v):
        if isinstance(v, float):
            return round(v, 4)
        return v
    return sorted(repr([n(v) for v in r]) for r in result.get("rows", []))


def clean_finding(f) -> dict | None:
    """A findings.jsonl record in a shape the hub can trust to read, or None. Agents have a shell: a record may be
    hand-written, half-written or malformed. Evidence keeps only well-formed items."""
    if not isinstance(f, dict) or not isinstance(f.get("id"), str) or not f["id"]:
        return None
    out = {k: f.get(k) for k in ("id", "ts", "task", "by", "headline", "claim", "kind", "impact", "sig")}
    out["headline"] = str(out.get("headline") or "")[:300]
    out["claim"] = str(out.get("claim") or "")[:2000]
    ev = []
    for e in f.get("evidence") if isinstance(f.get("evidence"), list) else []:
        if not isinstance(e, dict):
            continue
        e = dict(e)
        if e.get("kind") == "sql":
            r = e.get("result")
            if not (isinstance(r, dict) and isinstance(r.get("rows"), list) and all(isinstance(x, list) for x in r["rows"])):
                e["result"] = {"columns": [], "rows": [], "total": 0, "malformed": True}
            if not isinstance(e.get("query"), str):
                continue
        ev.append(e)
    out["evidence"] = ev
    return out


def verify_finding(f: dict, signed: bool = True) -> dict:
    """verify_finding, but never raises: a finding that breaks the checker is unverified, with the reason."""
    try:
        v = _verify(f)
    except Exception as ex:
        return {"verdict": "unverified", "score": 0.0, "reproducible": None, "grounded": [], "ungrounded": [],
                "notes": [f"the checker could not read this finding: {type(ex).__name__}"], "ts": round(time.time(), 3), "v": CHECK_VERSION}
    if not signed:
        v["notes"].insert(0, "not recorded with the finding command (hand-written into the file): cannot be verified")
        v["score"] = min(v["score"], 0.3)
        v["verdict"] = "unverified"
    return v


def _verify(f: dict) -> dict:
    """The hub's check of one finding: re-run its query, ground its numbers, check its files and quotes."""
    from . import desktools
    parts, notes = [], []
    claim = f.get("claim", "") + " " + f.get("headline", "")
    nums = claim_numbers(claim)
    cells: list[float] = []
    reproducible = None
    for ev in f.get("evidence", []):
        k = ev.get("kind")
        if k == "sql":
            res = desktools.run_sql(ev.get("query", ""), 20)
            if "error" in res:
                reproducible = False
                notes.append(f"query fails now: {res['error'][:160]}")
                parts.append(0.0)
                continue
            same = _norm_rows(res) == _norm_rows(ev.get("result", {}))
            reproducible = same if reproducible is None else (reproducible and same)
            if not same:
                notes.append("re-running the query gave different rows")
            cells += numeric_cells(res)
            parts.append(1.0 if same else 0.3)
        elif k == "file":
            p = Path(ev.get("path", ""))
            ok = p.exists() and p.stat().st_size > 0
            if ok and p.suffix.lower() in (".csv", ".parquet", ".xlsx"):
                try:
                    q = f"SELECT count(*) FROM read_{'parquet' if p.suffix == '.parquet' else 'csv_auto'}('{p}')"
                    if p.suffix.lower() == ".xlsx":
                        import polars as pl
                        n = pl.read_excel(p).height
                    else:
                        import duckdb
                        n = duckdb.sql(q).fetchone()[0]
                    ok = n > 0
                    if ok:
                        notes.append(f"{ev.get('rel', p.name)}: {n} rows")
                except Exception as ex:
                    ok = False
                    notes.append(f"{ev.get('rel', p.name)} does not parse: {str(ex)[:100]}")
            elif not ok:
                notes.append(f"{ev.get('rel', p.name)} is missing or empty")
            parts.append(1.0 if ok else 0.0)
        elif k == "doc":
            quote = " ".join(str(ev.get("quote", "")).lower().split())
            cat = desktools.catalog()
            d = desktools._find_doc(ev.get("file", ""), cat)
            if d is None:
                notes.append(f"no document {ev.get('file')}")
                parts.append(0.0)
                continue
            pages = desktools._pages(d)
            page = next((p for p in pages if p["n"] == ev.get("page")), None)
            text = " ".join((page or {}).get("text", "").lower().split())
            if not quote:
                parts.append(0.5)
                notes.append("cites a page without a quote")
            elif quote in text:
                parts.append(1.0)
            else:
                qw = words(quote)
                overlap = len(qw & words(text)) / max(1, len(qw))
                parts.append(1.0 if overlap >= 0.8 else 0.0)
                if overlap < 0.8:
                    notes.append("the quote is not on that page")
            cells += [v for v, _, _ in claim_numbers(text)]
    sizes = table_sizes()

    def ok(v, pct, raw):
        return grounded(v, pct, cells + sizes, raw) or grounded_derived(v, pct, cells, raw)
    matched = [raw for v, pct, raw in nums if ok(v, pct, raw)]
    missing = [raw for v, pct, raw in nums if not ok(v, pct, raw)]
    g = len(matched) / len(nums) if nums else (1.0 if cells else 0.5)
    if missing:
        notes.append("numbers not in the evidence: " + ", ".join(missing[:6]))
    if not nums:
        notes.append("the claim carries no number")
    base = sum(parts) / len(parts) if parts else 0.0
    score = round(0.4 * base + 0.6 * g, 3)
    if score >= 0.85 and not missing:
        verdict = "verified"
    elif g >= 0.5 and base >= 0.5:
        verdict = "partial"  # the evidence holds, but some numbers of the claim are not in it
    else:
        verdict = "unverified"
    return {"verdict": verdict, "score": score, "reproducible": reproducible, "grounded": matched,
            "ungrounded": missing, "notes": notes, "ts": round(time.time(), 3), "v": CHECK_VERSION}


# ---------------------------------------------------------------- the manager


class Desk:
    def __init__(self, hub):
        self.hub = hub
        self.home = Path(hub.cfg.data_dir) / "desk"
        self.home.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, dict] = {}
        self.loops: dict[str, asyncio.Task] = {}
        self.review_slots = asyncio.Semaphore(2)
        self.guide_slot = asyncio.Semaphore(1)
        self.guides = {}
        self.guide_tasks = {}
        self.review_progress: dict[str, list[dict]] = {}
        self.stops: dict[str, asyncio.Event] = {}
        self._tasks: dict[str, list[dict]] = {}  # one live list per job: the loop, notes and the demo worker share it
        self._soon: dict[str, asyncio.TimerHandle] = {}  # backup_soon(): one pending copy per job
        for d in sorted(self.home.iterdir()) if self.home.is_dir() else []:
            j = _read(d / "job.json", None)
            if isinstance(j, dict) and j.get("id"):
                if "key_since" not in j:  # a job from before findings were signed: judge its older findings the old way
                    j.setdefault("key", secrets.token_hex(16))
                    j["key_since"] = round(time.time(), 3)  # missions die with the hub; new ones get the key
                    _write(d / "job.json", j)
                self.jobs[j["id"]] = j

    # ------------------------------------------------------------ files

    def dir(self, jid: str) -> Path:
        return self.home / jid

    def job(self, jid: str) -> dict:
        j = self.jobs.get(jid)
        if j is None:
            raise ApiError(404, "no such desk job")
        return j

    def tasks(self, jid: str) -> list[dict]:
        if jid not in self._tasks:
            self._tasks[jid] = _read(self.dir(jid) / "tasks.json", [])
        return self._tasks[jid]

    def save(self, job: dict, tasks: list[dict] | None = None) -> None:
        d = self.dir(job["id"])
        _write(d / "job.json", job)
        seal = d / ".seal"  # the finding tool's key when dsh drops SABHA_DESK_KEY from the shell (it drops *KEY* names)
        if job.get("key") and not seal.exists():
            seal.write_text(job["key"], "utf-8")
        if tasks is not None:
            _write(d / "tasks.json", tasks)
        self.hub.bus.emit("desk.job", brief(job), ephemeral=True)

    def findings(self, jid: str) -> list[dict]:
        out, seen = [], set()
        p = self.dir(jid) / "findings.jsonl"
        if p.exists():
            for line in p.read_text("utf-8", errors="replace").splitlines():
                try:
                    f = json.loads(line)
                except ValueError:
                    continue
                f = clean_finding(f)
                if f is not None and f["id"] not in seen:
                    seen.add(f["id"])
                    job = self.jobs.get(jid) or {}
                    key = job.get("key", "")
                    legacy = not f.get("sig") and float(f.get("ts") or 0) < float(job.get("key_since") or 0)
                    f["signed"] = legacy or (bool(key) and f.get("sig") == sign(key, f))
                    m = re.match(r"(t\d+)", str(f.get("task") or ""))  # an agent once wrote "t1_analyze"
                    if m:
                        f["task"] = m.group(1)
                    out.append(f)
        checks = _read(self.dir(jid) / "checks.json", {})
        for f in out:
            f["check"] = checks.get(f["id"])
        return out

    def artifacts(self, jid: str) -> list[dict]:
        root = self.dir(jid) / "work"
        out = []
        for p in sorted((root / "out").rglob("*")) if (root / "out").is_dir() else []:
            if p.is_file():
                out.append({"path": p.relative_to(root).as_posix(), "bytes": p.stat().st_size, "mtime": p.stat().st_mtime})
        return out[:300]

    # ------------------------------------------------------------ API

    def list(self) -> dict:
        return {"jobs": [brief(j) for j in sorted(self.jobs.values(), key=lambda j: -j.get("created", 0))],
                "drive": self.hub.drive.list()}

    def detail(self, jid: str) -> dict:
        job = self.job(jid)
        report = ""
        rp = self.dir(jid) / "report.md"
        if rp.exists():
            report = rp.read_text("utf-8", errors="replace")
        tasks = [dict(t) for t in self.tasks(jid)]
        for t in tasks:
            m = self.hub.store.missions.get(t.get("mission_id") or "")
            t["mission_status"] = m.get("status") if m else None
        sources = self.review_progress.get(jid)
        if sources is None and job.get("mode") == "review":
            sources = _read(self.dir(jid) / "review.json", [])
        return {"job": brief(job), "sources": sources or [],
                "tasks": tasks, "findings": self.findings(jid), "report": report,
                "artifacts": self.artifacts(jid), "rewards": self.reward_summary(jid)}

    def create(self, body: dict) -> dict:
        goal = str(body.get("goal") or "").strip()[:4000]
        review = body.get("mode") == "review"
        files = body.get("files", [])
        if not isinstance(files, list) or not all(isinstance(x, str) and x for x in files):
            raise ApiError(400, "files must be a list of file names")
        files = list(dict.fromkeys(files))
        if review and not files:
            raise ApiError(400, "Select documents to review")
        limit = 500 if review else 200
        if len(files) > limit:
            raise ApiError(400, f"Select at most {limit} files per job")
        for f in files:
            self.hub.drive.get(f)  # 404 for a file that is not in the drive
        ready = [e for e in self.hub.drive.index.values() if e.get("status") == "ready" and (not files or e["name"] in files)]
        if len(ready) > limit:
            raise ApiError(400, f"Select at most {limit} files per job")
        if review and (len(ready) != len(files) or any(e["kind"] not in ("doc", "table") for e in ready)):
            raise ApiError(400, "Review needs loaded documents or tables.")
        if not ready:
            raise ApiError(400, "no ready files: upload a table or a document to the drive first (or wait for it to load)")
        try:
            hours = float(body.get("hours", 1))
        except (TypeError, ValueError):
            raise ApiError(400, "hours must be a number")
        hours = max(0.0, min(hours, 12.0))
        until_done = bool(body.get("until_done")) and not review
        if until_done:
            hours = 12.0  # the cap: a box session; the job ends sooner when its work is done
        workers = max(1, min(int(body.get("workers") or 2), len(WORKERS)))
        jid = new_id("dj")
        title = str(body.get("title") or "").strip()[:100] or (goal[:70] if goal else "Work on " + ", ".join(e["name"] for e in ready[:2]))
        job = {"id": jid, "title": title, "goal": goal, "files": [e["name"] for e in ready], "hours": hours,
               "workers": workers, "created": now(), "started": now(), "ends_at": self._deadline(hours), "until_done": until_done,
               "status": "running", "phase": "orienting", "wave": 0, "understanding": "", "next": "",
               "notes": [], "error": "", "stats": {}, "workers_ids": [], "key": secrets.token_hex(16), "key_since": 0}
        if review:
            job.update(mode="review", phase="reading", synthesis=body.get("synthesis") is True,
                       versions={e["name"]: e["mtime"] for e in ready},
                       title=goal[:70] or f"Review of {len(ready)} documents",
                       stats={"done": 0, "tasks": len(ready)})
        d = self.dir(jid)
        (d / "work" / "out").mkdir(parents=True, exist_ok=True)
        self.jobs[jid] = job
        self.save(job, [])
        self._launch(jid)
        return brief(job)

    def _deadline(self, hours: float) -> float:
        if hours <= 0:
            return float(self.hub.session_end) - 600
        return time.time() + hours * 3600

    def note(self, jid: str, text: str) -> dict:
        job = self.job(jid)
        if job.get("mode") == "review":
            raise ApiError(400, "Start a new review to change the focus")
        text = str(text or "").strip()[:2000]
        if not text:
            raise ApiError(400, "text must be a non-empty string")
        tasks = self.tasks(jid)
        t = self._new_task(tasks, {"title": text[:200], "kind": "answer", "why": "the person asked", "how": text,
                                   "priority": 0}, origin="note", wave=job["wave"])
        job["notes"].append({"ts": now(), "text": text, "task": t["id"] if t else ""})
        self.save(job, tasks)
        if job["status"] not in ("running", "finishing"):
            self.resume(jid, {"hours": 0.5})
        return {"ok": True, "task": t}

    def stop(self, jid: str, how: str = "finish") -> dict:
        job = self.job(jid)
        if job["status"] not in ("running", "finishing"):
            return brief(job)
        job["stop"] = "now" if how == "now" else "finish"
        job["status"] = "finishing"
        self.save(job)
        ev = self.stops.get(jid)
        if ev:
            ev.set()
        return brief(job)

    def resume(self, jid: str, body: dict) -> dict:
        job = self.job(jid)
        if jid in self.loops and not self.loops[jid].done():
            return brief(job)
        if jid in self.guide_tasks:
            raise ApiError(409, "Wait for the guide to finish checking sources")
        hours = max(0.0, min(float(body.get("hours") or 1), 12.0))
        if body.get("until_done") and job.get("mode") != "review":
            job["until_done"], hours = True, 12.0
        job.update(status="running", phase="working", ends_at=self._deadline(hours), error="")
        job.pop("stop", None)
        self.save(job)
        self._launch(jid)
        return brief(job)

    async def delete(self, jid: str) -> None:
        job = self.job(jid)
        if job["status"] in ("running", "finishing"):
            self.stop(jid, "now")
            t = self.loops.get(jid)
            if t:
                await asyncio.wait({t}, timeout=20)
        if jid in self.guide_tasks:
            await self.guide_tasks[jid]
        self.guides.pop(jid, None)
        self.jobs.pop(jid, None)
        self._tasks.pop(jid, None)
        await asyncio.to_thread(shutil.rmtree, self.dir(jid), True)

    # ------------------------------------------------------------ lifecycle

    # ------------------------------------------------------------ copies that outlive the box

    def backup(self, job: dict, final: bool = False) -> None:
        """Copy the job's results to the drive's Hugging Face dataset, under desk/<job id>/: a Kaggle session ends
        at 12 h and takes /kaggle/working with it. Only what changed is sent. The job's signing key never leaves."""
        try:
            sync = self.hub.drive.sync
            if not sync.token():
                return
            jid, d = job["id"], self.dir(job["id"])
            safe = {k: v for k, v in job.items() if k != "key"}
            items = {f"desk/{jid}/job.json": json.dumps(safe, indent=1, default=str).encode()}
            for name in KEPT:
                items[f"desk/{jid}/{name}"] = d / name
            guide = _snapshot(d / "guide.sqlite")  # a review's guide holds the owner's decisions and notes
            if guide is not None:
                items[f"desk/{jid}/guide.sqlite"] = guide
            for a in self.artifacts(jid):
                items[f"desk/{jid}/{a['path']}"] = d / "work" / a["path"]
            sync.mirror_later(items, f"sabha desk: {job.get('title', jid)[:60]} ({'final' if final else job.get('phase') or 'running'})")
        except Exception:  # noqa: BLE001  (a copy must never stop the job)
            log.exception("desk backup %s", job.get("id"))

    def backup_soon(self, job: dict, delay: float = 45) -> None:
        """Copy once after a burst of guide decisions settles."""
        old = self._soon.pop(job["id"], None)
        if old:
            old.cancel()
        self._soon[job["id"]] = asyncio.get_running_loop().call_later(delay, self.backup, job, True)

    def restore(self) -> list[str]:
        """Bring back the jobs an earlier box copied to the dataset: a new Colab or Kaggle session starts empty.
        Jobs this box already has are left alone. Returns the ids restored."""
        sync = self.hub.drive.sync
        if not sync.token():
            return []
        from .drive import _hf_symbols
        _, _, hf_hub_download = _hf_symbols()
        with sync.lock:
            if not sync.state["linked"]:
                sync.link()
            api, repo = sync.api(), sync.state["repo"]
            names = api.list_repo_files(repo, repo_type="dataset")
        by_job: dict[str, list[str]] = {}
        for f in names:
            parts = f.split("/", 2)
            if len(parts) == 3 and parts[0] == "desk" and re.fullmatch(r"dj_[A-Za-z0-9]+", parts[1]) \
                    and ".." not in parts[2].split("/") and not parts[2].startswith("/"):
                by_job.setdefault(parts[1], []).append(parts[2])
        got = []
        for jid, files in sorted(by_job.items()):
            if jid in self.jobs or "job.json" not in files:
                continue
            stage = self.home / f".restore-{jid}"
            try:
                for rel in files:
                    hf_hub_download(repo, f"desk/{jid}/{rel}", repo_type="dataset", token=sync.token(),
                                    local_dir=str(stage))
                d = self.dir(jid)
                for rel in files:  # the job's own records at the top, everything it built under work/
                    dest = d / rel if rel in KEPT + ("job.json", "guide.sqlite") else d / "work" / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(stage / "desk" / jid / rel), dest)
                j = _read(d / "job.json", None)
                if not isinstance(j, dict) or j.get("id") != jid:
                    shutil.rmtree(d, True)
                    continue
                if j.get("status") in ("running", "finishing"):
                    j.update(status="stopped", phase="stopped",
                             error="The box ended before this job finished. Restored from the cloud copy.")
                j.update(key=secrets.token_hex(16), key_since=round(time.time(), 3), restored=now())
                _write(d / "job.json", j)
                self.jobs[jid] = j
                got.append(jid)
            except Exception:  # noqa: BLE001  (one bad copy must not stop the rest)
                log.exception("desk restore %s", jid)
            finally:
                shutil.rmtree(stage, True)
        return got

    async def _restore(self) -> None:
        try:
            got = await asyncio.to_thread(self.restore)
            if got:
                log.info("desk: restored %d jobs from the cloud copy", len(got))
        except Exception:  # noqa: BLE001
            log.exception("desk restore")

    def box_status(self) -> dict:
        """What box/status.json in the dataset says: when the hub last spoke, its address and the jobs.
        The address goes WITHOUT the token (whoever has the token controls the box)."""
        link = ""
        try:
            link = (Path(self.hub.cfg.data_dir) / "link.txt").read_text("utf-8").strip().split("#")[0]
        except OSError:
            pass
        jobs = [{k: j.get(k) for k in ("id", "title", "status", "phase", "wave", "ends_at", "ended", "stats", "error")}
                for j in sorted(self.jobs.values(), key=lambda j: -j.get("created", 0))[:10]]
        return {"ts": now(), "utc": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "link": link, "jobs": jobs}

    async def _heartbeat(self) -> None:
        while True:
            try:
                if self.hub.drive.sync.token():
                    st = self.box_status()
                    self.hub.drive.sync.mirror_later({"box/status.json": json.dumps(st, indent=1, default=str).encode()},
                                                     "sabha box: status")
            except Exception:  # noqa: BLE001
                log.exception("box status")
            await asyncio.sleep(BACKUP_S)

    def start(self) -> None:
        self._beat = asyncio.create_task(self._heartbeat())
        self._restoring = asyncio.create_task(self._restore())
        for jid, j in self.jobs.items():
            if j.get("status") in ("running", "finishing"):
                tasks = self.tasks(jid)
                for t in tasks:  # the missions died with the old hub
                    if t["status"] == "doing":
                        t["status"], t["mission_id"] = "todo", None
                self.save(j, tasks)
                self._launch(jid)

    async def close(self) -> None:
        if getattr(self, "_beat", None):
            self._beat.cancel()
        for t in list(self.guide_tasks.values()):
            t.cancel()
        for t in self.loops.values():
            t.cancel()
        if self.loops:
            await asyncio.wait(set(self.loops.values()), timeout=5)

    def _launch(self, jid: str) -> None:
        self.stops[jid] = asyncio.Event()
        self.loops[jid] = asyncio.create_task(self._loop(jid))

    async def _loop(self, jid: str) -> None:
        job = self.jobs[jid]
        stop = self.stops[jid]
        try:
            if job.get("mode") == "review":
                from .desk_review import run
                try:
                    async with self.review_slots:
                        await run(self, job, stop)
                        self.backup(job, final=True)
                        if job["status"] == "finished" and hasattr(self.hub.drive, "path_of"):
                            from . import desk_guide
                            desk_guide.start(self, job, force=True)
                finally:
                    self.review_progress.pop(jid, None)
                return
            await self._wait_models(job, stop)
            self._ensure_workers(job)
            if not job.get("understanding") and not stop.is_set():
                await self._orient(job)
            last_plan = last_backup = 0.0
            errors = quiet = 0
            while not stop.is_set() and time.time() < job["ends_at"]:
                tasks = self.tasks(jid)
                try:
                    await self._reap(job, tasks)
                    await self._verify_new(job, tasks)
                    todo = [t for t in tasks if t["status"] == "todo"]
                    doing = [t for t in tasks if t["status"] == "doing"]
                    if len(todo) < job["workers"] and time.time() - last_plan > 60:
                        last_plan = time.time()
                        await self._plan(job, tasks)
                        await self._report(job)
                        todo = [t for t in tasks if t["status"] == "todo"]
                        # Until done: finished when every task is done and the planner twice finds nothing to add.
                        quiet = quiet + 1 if not todo and not doing else 0
                    if job.get("until_done") and quiet >= 2:
                        job["phase"] = "done"
                        break
                    while len(doing) < job["workers"] and todo:
                        todo.sort(key=lambda t: (t.get("priority", 2), t["created"]))
                        t = todo.pop(0)
                        await self._dispatch(job, tasks, t)
                        doing.append(t)
                    job["phase"] = "working"
                    job["stats"] = self._stats(jid, tasks)
                    errors = 0
                except asyncio.CancelledError:
                    raise
                except Exception as ex:  # one bad tick (a malformed record, a full disk) must not end hours of work
                    errors += 1
                    log.exception("desk job %s tick", jid)
                    job["error"] = f"{type(ex).__name__}: {ex}"[:300]
                    if errors >= 20:
                        raise
                self.save(job, tasks)
                if time.time() - last_backup > BACKUP_S:
                    last_backup = time.time()
                    self.backup(job)
                try:
                    await asyncio.wait_for(stop.wait(), TICK_S)
                except asyncio.TimeoutError:
                    pass
            await self._finish(job)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log.exception("desk job %s", jid)
            job.update(status="failed", phase="failed", error=f"{type(ex).__name__}: {ex}"[:300])
            self.save(job)
            self.backup(job, final=True)

    async def _wait_models(self, job: dict, stop: asyncio.Event) -> None:
        while not stop.is_set():
            m = self.hub.nirmana._model_for("deep")
            if m is not None and (m.get("status") == "ready" or m.get("kind") == "mock"):
                return
            job["phase"] = "waiting for models"
            self.save(job)
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except asyncio.TimeoutError:
                pass

    def _ensure_workers(self, job: dict) -> None:
        store = self.hub.store
        ids = []
        for name, role, hue, persona in WORKERS[:job["workers"]]:
            agent = next((a for a in store.agents.values() if a.get("name") == name), None)
            model = self.hub.nirmana._model_for(role) or self.hub.nirmana._model_for("deep")
            if agent is None:
                agent = self.hub.create_agent({"name": name, "role": "desk worker", "persona": persona,
                                               "model_id": model["id"] if model else "", "hue": hue,
                                               "harness": "mock" if (model is None or model.get("kind") == "mock") else "dsh"})
            ids.append(agent["id"])
        job["workers_ids"] = ids

    def _model(self, role: str = "deep") -> dict | None:
        return self.hub.nirmana._model_for(role) or self.hub.nirmana._model_for("deep")

    async def _ask(self, job: dict, system: str, user: str, max_tokens: int = 2000, step: str = "") -> str:
        model = self._model("reader" if step == "review-batch" else "deep")
        if model is None or model.get("kind") == "mock":
            return ""
        model = self.hub.router.should_route_model(model) or model
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:
            with exchanges.recording(exchanges.path_for(str(self.hub.cfg.data_dir), "desk", job["id"]), track="lead", step=step):
                text, _thinking, _usage = await stream_chat(self.hub.http, model, msgs, max_tokens=max_tokens, timeout_s=600)
            return strip_think(text)
        except ChatError as ex:
            log.warning("desk %s: %s", step, ex)
            return ""

    # ------------------------------------------------------------ brief of the data

    def data_brief(self, job: dict, long: bool = False) -> str:
        lines = []
        for name in job["files"]:
            e = self.hub.drive.index.get(name)
            if not e or e.get("status") != "ready":
                continue
            for t in e.get("tables", []):
                cols = t.get("columns", [])
                if long:
                    cs = "; ".join(f"{c['name']} ({c.get('type', '')}{', ' + str(c.get('min')) + '..' + str(c.get('max')) if c.get('min') not in (None, '') else ''})"
                                   for c in cols[:40])
                else:
                    cs = ", ".join(f"{c['name']}:{_short_type(c.get('type', ''))}" for c in cols[:40])
                more = f" (+{len(cols) - 40} more)" if len(cols) > 40 else ""
                lines.append(f"- table {t['name']}: {t['rows']:,} rows, from {name}{' sheet ' + t['sheet'] if t.get('sheet') else ''}. Columns: {cs}{more}")
            if e.get("pages"):
                text = ""
                if long:  # the lead reads short documents whole (a policy, a contract): rules to test the data against
                    try:
                        pages = json.loads(Path(e.get("text_path", "")).read_text("utf-8"))
                        text = " ".join(" ".join(p.get("text", "") for p in pages).split())[:3000]
                    except (OSError, ValueError):
                        text = ""
                lines.append(f"- document {name}: {e['pages']} pages. " + (f"Text: {text}" if text else f"Starts: {e.get('preview', '')[:200]}"))
        return "\n".join(lines) or "- (no ready files)"

    # ------------------------------------------------------------ orient

    async def _orient(self, job: dict) -> None:
        job["phase"] = "orienting"
        self.save(job)
        health = await asyncio.to_thread(self._health_scan, job)
        tasks = self.tasks(job["id"])
        n = job["workers"] * 2 + 2
        text = await self._ask(job, PLAN_SYSTEM, ORIENT_PROMPT.format(
            goal=job["goal"] or "(none given: find what matters most in this data)", brief=self.data_brief(job, True),
            health=("WHAT THE HUB ALREADY CHECKED:\n" + "\n".join(health)) if health else "", n=n), 2500, "orient")
        d = parse_json(text)
        job["understanding"] = str(d.get("understanding") or "").strip()[:1500]
        added = self._add_tasks(job, tasks, d.get("tasks"), "plan")
        if added < 2:  # the model gave nothing usable (or this is the demo): tasks from the schema
            self._add_tasks(job, tasks, self._schema_tasks(job), "hub")
        job["wave"] = 1
        self.save(job, tasks)

    def _health_scan(self, job: dict) -> list[str]:
        """Checks the hub runs itself on every table: exact duplicate rows and nearly empty columns.
        Each one found becomes a finding with its query as evidence (verified by construction)."""
        from . import desktools
        lines = []
        for name in job["files"]:
            e = self.hub.drive.index.get(name) or {}
            for t in e.get("tables", []):
                tn = t["name"]
                q = f'SELECT count(*) AS total_rows, count(*) - (SELECT count(*) FROM (SELECT DISTINCT * FROM "{tn}")) AS duplicate_rows FROM "{tn}"'
                res = desktools.run_sql(q, 5, timeout=120)
                if "error" not in res and res["rows"] and (res["rows"][0][1] or 0) > 0:
                    total, dup = res["rows"][0]
                    self._hub_finding(job, f"{dup:,} exact duplicate rows in {tn}",
                                      f"{tn} has {dup} rows that exactly repeat another row, out of {total} rows.",
                                      q, res, "data-quality", "high" if dup / max(total, 1) > 0.01 else "medium")
                    lines.append(f"- {tn}: {dup} exact duplicate rows of {total}")
                empty = [c["name"] for c in t.get("columns", []) if float(c.get("nulls") or 0) >= 50]
                if empty:
                    cols = ", ".join(f'round(100.0 * count(*) FILTER (WHERE "{c}" IS NULL) / count(*), 1) AS "{c} null %"' for c in empty[:6])
                    q2 = f'SELECT {cols} FROM "{tn}"'
                    res2 = desktools.run_sql(q2, 5, timeout=120)
                    if "error" not in res2:
                        vals = ", ".join(f"{c} {v}%" for c, v in zip(empty, res2["rows"][0] if res2["rows"] else []))
                        self._hub_finding(job, f"Mostly empty columns in {tn}", f"Share of empty values: {vals}.",
                                          q2, res2, "data-quality", "low")
                        lines.append(f"- {tn}: mostly empty columns: {', '.join(empty[:6])}")
        return lines

    def _hub_finding(self, job, headline, claim, query, res, kind, impact) -> None:
        if any(f.get("by") == "hub" and f.get("headline") == headline for f in self.findings(job["id"])):
            return  # a hub restart during orient runs the health scan again: seen as the same finding twice
        rec = {"id": "F" + new_id("h")[-6:], "ts": round(time.time(), 3), "task": "hub", "by": "hub",
               "headline": headline, "claim": claim, "kind": kind, "impact": impact,
               "evidence": [{"kind": "sql", "query": query, "result": res}]}
        rec["sig"] = sign(job.setdefault("key", secrets.token_hex(16)), rec)
        with open(self.dir(job["id"]) / "findings.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def _schema_tasks(self, job: dict) -> list[dict]:
        """Concrete tasks read off the schema: the fallback when the lead's plan is unusable, and the demo's plan."""
        out = []
        for name in job["files"]:
            e = self.hub.drive.index.get(name) or {}
            for t in e.get("tables", []):
                cols = t.get("columns", [])
                nums = [c["name"] for c in cols if re.search(r"INT|DOUBLE|DECIMAL|FLOAT|BIGINT|REAL|NUMERIC", c.get("type", ""), re.I)
                        and not re.search(r"\bid\b|_id$|code|year|zip|phone", c["name"], re.I)]
                cats = [c["name"] for c in cols if re.search(r"VARCHAR|TEXT|STRING", c.get("type", ""), re.I)
                        and 1 < int(c.get("distinct") or 0) <= 60]
                dates = [c["name"] for c in cols if re.search(r"DATE|TIMESTAMP", c.get("type", ""), re.I)]
                tn = t["name"]
                if nums and cats:
                    out.append({"title": f"Break down {nums[0]} by {cats[0]} in {tn}: top 10 and each one's share of the total",
                                "kind": "analyze", "why": "where the totals come from", "how": f"GROUP BY \"{cats[0]}\"", "priority": 1})
                if nums and dates:
                    out.append({"title": f"Monthly trend of {nums[0]} in {tn} and the months that break the pattern",
                                "kind": "analyze", "why": "changes over time", "how": f"date_trunc('month', \"{dates[0]}\")", "priority": 1})
                if nums:
                    out.append({"title": f"Find outliers in {nums[0]} in {tn} (beyond 3 IQR) and what they have in common",
                                "kind": "drill", "why": "unusual values often hide errors or big events", "how": "quantiles, then group the outliers", "priority": 2})
                if len(nums) >= 2:
                    out.append({"title": f"Check whether {nums[0]} and {nums[1]} in {tn} tie out (ratio, sign, impossible combinations)",
                                "kind": "check", "why": "totals that do not tie out point to errors", "how": "compare per row and in total", "priority": 2})
        for name in job["files"]:
            e = self.hub.drive.index.get(name) or {}
            if e.get("pages") and not e.get("tables"):
                out.append({"title": f"Extract every figure (amount, date, party) stated in {name} into out/{Path(name).stem}_figures.csv",
                            "kind": "build", "why": "turns the document into data the team can check", "how": "docs read page by page", "priority": 1})
        return out[:10]

    # ------------------------------------------------------------ tasks

    def _new_task(self, tasks: list[dict], spec: dict, origin: str, wave: int) -> dict | None:
        title = " ".join(str(spec.get("title") or "").split())[:240]
        if len(title) < 8:
            return None
        if origin != "note":
            if SUMMARY_WORDS.search(title) and not re.search(r"\d|build|out/|check|compute|count|sum", title, re.I):
                return None  # a summarising task: refused
            if any(similar(title, t["title"]) >= 0.6 for t in tasks):
                return None
        kind = str(spec.get("kind") or "analyze").lower()
        try:
            pri = int(spec.get("priority", 2))
        except (TypeError, ValueError):
            pri = 2
        t = {"id": f"t{len(tasks) + 1}", "title": title, "kind": kind if kind in KINDS else "analyze",
             "why": str(spec.get("why") or "")[:400], "how": str(spec.get("how") or "")[:600],
             "priority": max(0, min(pri, 3)), "status": "todo", "origin": origin, "wave": wave,
             "created": now(), "started": None, "ended": None, "tries": 0, "mission_id": None, "agent_id": None,
             "findings": [], "result": "", "score": None}
        tasks.append(t)
        return t

    def _add_tasks(self, job: dict, tasks: list[dict], specs, origin: str) -> int:
        n = 0
        for s in specs if isinstance(specs, list) else []:
            if isinstance(s, dict) and self._new_task(tasks, s, origin, job.get("wave", 0) + (origin == "plan")):
                n += 1
        return n

    def _known(self, jid: str, limit: int = 14) -> str:
        fs = self.findings(jid)
        order = {"verified": 0, "partial": 1, None: 2, "unverified": 3}
        fs.sort(key=lambda f: (order.get((f.get("check") or {}).get("verdict")), {"high": 0, "medium": 1, "low": 2}.get(f.get("impact"), 1)))
        out = []
        for f in fs[:limit]:
            v = (f.get("check") or {}).get("verdict") or "checking"
            out.append(f"- [{f['id']}] ({v}, {f.get('kind')}) {f.get('headline')}: {str(f.get('claim'))[:260]}")
        return "\n".join(out) or "- nothing yet"

    def _task_prompt(self, job: dict, t: dict) -> str:
        known = self._known(job["id"], 8)
        retry = ""
        if t["tries"] >= 1 and t.get("result"):
            retry = ("\nYOUR LAST ATTEMPT AT THIS TASK recorded no verified finding. What you said then:\n"
                     + t["result"][:800] + "\nThis time run the queries and record the result with `finding` and --sql.\n")
        return TASK_PROMPT.format(goal=job["goal"] or "(none given: find what matters most in this data)", tid=t["id"],
                                  kind=t["kind"], title=t["title"], why=t["why"] or "-",
                                  how=("Suggested approach: " + t["how"] + "\n") if t.get("how") else "",
                                  brief=self.data_brief(job), known=("\nFINDINGS SO FAR (build on them, do not repeat):\n" + known + "\n") if known != "- nothing yet" else "",
                                  retry=retry)

    async def _dispatch(self, job: dict, tasks: list[dict], t: dict) -> None:
        busy = {x.get("agent_id") for x in tasks if x["status"] == "doing"}
        free = [a for a in job["workers_ids"] if a not in busy and a in self.hub.store.agents]
        if not free:
            return
        agent_id = free[0]
        t["tries"] += 1
        t.update(status="doing", started=now(), agent_id=agent_id, ended=None, nudged=False)
        agent = self.hub.store.agents[agent_id]
        if agent.get("harness") == "mock":
            t["mission_id"] = None
            asyncio.create_task(self._mock_work(job, t))
            return
        body = {"prompt": self._task_prompt(job, t), "agent_id": agent_id,
                "title": f"Desk · {t['title'][:90]}",
                "_workspace": f"desk/{job['id']}/work",
                "_env": {"SABHA_DESK": str(self.dir(job["id"])), "SABHA_DESK_TASK": t["id"],
                         "SABHA_DESK_KEY": job.setdefault("key", secrets.token_hex(16))},
                "_desk": {"job": job["id"], "task": t["id"]}}
        try:
            m = await self.hub.missions.create(body)
            t["mission_id"] = m["id"]
        except ApiError as ex:
            t.update(status="failed", result=f"could not start: {ex}", ended=now())

    async def _mock_work(self, job: dict, t: dict) -> None:
        """Demo worker (no models): runs one real query for the task and records it, so the loop can be seen end to end."""
        from . import desktools
        await asyncio.sleep(3)
        cat = desktools.catalog()
        table = next((x for x in cat.get("tables", []) if x["file"] in job["files"]), None)
        if table:
            q = f'SELECT count(*) AS rows FROM "{table["name"]}"'
            res = await asyncio.to_thread(desktools.run_sql, q, 5)
            if "error" not in res:
                n = res["rows"][0][0]
                rec = {"id": "F" + new_id("m")[-6:], "ts": round(time.time(), 3), "task": t["id"], "by": "mock",
                       "headline": f"{table['name']} has {n:,} rows", "claim": f"The table {table['name']} holds {n} rows.",
                       "kind": "insight", "impact": "low", "evidence": [{"kind": "sql", "query": q, "result": res}]}
                rec["sig"] = sign(job.setdefault("key", secrets.token_hex(16)), rec)
                with open(self.dir(job["id"]) / "findings.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, default=str) + "\n")
        t["mock_done"] = True

    async def _reap(self, job: dict, tasks: list[dict]) -> None:
        for t in tasks:
            if t["status"] != "doing":
                continue
            if t.get("mission_id"):
                m = self.hub.store.missions.get(t["mission_id"])
                if m is None:
                    t.update(status="failed", result="the mission was deleted", ended=now())
                    continue
                if m.get("status") not in FINISHED:
                    age = time.time() - (t.get("started") or time.time())
                    mine = any(f.get("task") == t["id"] for f in self.findings(job["id"]))
                    if age > NUDGE_S and not mine and not t.get("nudged"):
                        # small models explore and forget to record: interrupt the run, same session, one instruction
                        t["nudged"] = True
                        try:
                            await self.hub.missions.note(m["id"], {"text": NUDGE, "interrupt": True})
                        except ApiError:
                            pass
                    elif age > TASK_MAX_S:
                        await self.hub.missions.stop(m["id"])
                    continue
                t["result"] = (m.get("result_text") or m.get("error") or "")[-1500:]
                ok = m.get("status") == "done"
            elif t.get("mock_done"):
                ok = True
                t["result"] = "demo worker: counted the rows"
            else:
                continue
            mine = [f for f in self.findings(job["id"]) if f.get("task") == t["id"]]
            t["findings"] = [f["id"] for f in mine]
            t["ended"] = now()
            if mine:
                t["status"] = "done"
            elif t["tries"] < MAX_TRIES and job["status"] == "running":
                t["status"], t["mission_id"] = "todo", None  # once more, told what went wrong
                t["priority"] = min(t.get("priority", 2), 1)
            else:
                t["status"] = "done" if ok else "failed"

    async def _verify_new(self, job: dict, tasks: list[dict]) -> None:
        jid = job["id"]
        checks = _read(self.dir(jid) / "checks.json", {})
        # new findings, and any judged unsigned that now count as signed (a job from before signing got its key)
        new = [f for f in self.findings(jid) if f["id"] not in checks
               or (f.get("signed") and "hand-written" in " ".join(checks[f["id"]].get("notes") or []))
               or int(checks[f["id"]].get("v") or 1) < CHECK_VERSION]
        if not new:
            return
        for f in new[:6]:
            checks[f["id"]] = await asyncio.to_thread(verify_finding, f, f.get("signed", False))
        _write(self.dir(jid) / "checks.json", checks)
        # task scores: the reward each finished task earned (RL signal; sabha/deskgym.py)
        for t in tasks:
            if t["status"] in ("done", "failed") and t.get("score") is None and all(fid in checks for fid in t["findings"]):
                scores = [checks[fid]["score"] for fid in t["findings"]]
                t["score"] = round(max(scores) * 0.7 + (sum(scores) / len(scores)) * 0.3, 3) if scores else 0.0
                self._reward(job, t, [checks[fid] for fid in t["findings"]])
        for f in new[:6]:
            self.hub.bus.emit("desk.finding", {"job": jid, "id": f["id"], "headline": f.get("headline"),
                                               "verdict": checks[f["id"]]["verdict"]}, ephemeral=True)

    def _reward(self, job: dict, t: dict, checks: list[dict]) -> None:
        agent = self.hub.store.agents.get(t.get("agent_id") or "", {})
        model = self.hub.store.models.get(agent.get("model_id", ""), {})
        rec = {"ts": now(), "job": job["id"], "task": t["id"], "kind": t["kind"], "title": t["title"],
               "mission_id": t.get("mission_id"), "agent": agent.get("name"), "model": model.get("served_name") or model.get("name"),
               "hf": model.get("hf") or model.get("model") or "", "tries": t["tries"], "score": t["score"],
               "findings": len(checks), "verdicts": [c["verdict"] for c in checks],
               "prompt": self._task_prompt(job, {**t, "tries": 0})}
        with open(self.dir(job["id"]) / "rewards.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def reward_summary(self, jid: str) -> dict:
        p = self.dir(jid) / "rewards.jsonl"
        rows = []
        if p.exists():
            for line in p.read_text("utf-8", errors="replace").splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
        by: dict[str, list[float]] = {}
        for r in rows:
            by.setdefault(f"{r.get('agent')} ({r.get('model')})", []).append(float(r.get("score") or 0))
        return {"tasks": len(rows), "mean": round(sum(float(r.get("score") or 0) for r in rows) / len(rows), 3) if rows else None,
                "by_agent": {k: {"n": len(v), "mean": round(sum(v) / len(v), 3)} for k, v in by.items()}}

    # ------------------------------------------------------------ plan, report, finish

    async def _plan(self, job: dict, tasks: list[dict]) -> None:
        job["phase"] = "planning"
        self.save(job, tasks)
        done = "\n".join(f"- {t['id']} [{t['status']}{', score ' + str(t['score']) if t.get('score') is not None else ''}] {t['title']}"
                         for t in tasks[-30:]) or "- none"
        suggest = "\n".join(f"- {t['id']}: {t['result'].strip().splitlines()[-1][:300]}" for t in tasks
                            if t["status"] == "done" and t.get("result", "").strip())[-2500:] or "- none"
        notes = "\n".join(f"- {n['text']}" for n in job["notes"][-8:]) or "- none"
        n = max(2, job["workers"] + 1)
        text = await self._ask(job, PLAN_SYSTEM, PLAN_PROMPT.format(
            goal=job["goal"] or "(none given: find what matters most in this data)", brief=self.data_brief(job),
            known=self._known(job["id"]), done=done, notes=notes, suggest=suggest, n=n), 2000, f"plan w{job['wave'] + 1}")
        d = parse_json(text)
        if d.get("next"):
            job["next"] = str(d["next"])[:400]
        added = self._add_tasks(job, tasks, d.get("tasks"), "plan")
        if added == 0 and not [t for t in tasks if t["status"] in ("todo", "doing")]:
            added = self._add_tasks(job, tasks, self._schema_tasks(job), "hub")
        job["wave"] += 1
        self.save(job, tasks)

    async def _report(self, job: dict) -> None:
        jid = job["id"]
        fs = self.findings(jid)
        if not fs:
            return
        job["phase"] = "writing the report"
        self.save(job)
        lines = []
        for f in fs[-40:]:
            c = f.get("check") or {}
            lines.append(f"- [{f['id']}] {c.get('verdict', 'checking')} | {f.get('kind')} | impact {f.get('impact')} | "
                         f"{f.get('headline')}: {str(f.get('claim'))[:400]}")
        files = "\n".join(f"- {a['path']} ({a['bytes']:,} bytes)" for a in self.artifacts(jid)[:30]) or "- none"
        notes = "\n".join(f"- {n['text']}" for n in job["notes"][-8:]) or "- none"
        text = await self._ask(job, "You write clear, honest data reports.", REPORT_PROMPT.format(
            goal=job["goal"] or "(none given)", understanding=job.get("understanding") or "-",
            findings="\n".join(lines), files=files, notes=notes), 2500, "report")
        if not text.strip():  # demo or model down: the findings as a plain list
            text = "## What we found\n" + "\n".join(f"- {f.get('headline')} [{f['id']}]" for f in fs)
        head = f"# {job['title']}\n\n*Wave {job['wave']} · {len(fs)} findings · updated {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}*\n\n"
        (self.dir(jid) / "report.md").write_text(head + text.strip() + "\n", "utf-8")

    async def _finish(self, job: dict) -> None:
        jid = job["id"]
        job["phase"] = "finishing"
        self.save(job)
        tasks = self.tasks(jid)
        if job.get("stop") == "now":
            for t in tasks:
                if t["status"] == "doing" and t.get("mission_id"):
                    try:
                        await self.hub.missions.stop(t["mission_id"])
                    except ApiError:
                        pass
        deadline = time.time() + 15 * 60
        while any(t["status"] == "doing" for t in tasks) and time.time() < deadline:
            await self._reap(job, tasks)
            self.save(job, tasks)
            await asyncio.sleep(TICK_S)
        for t in tasks:
            if t["status"] == "todo":
                t["status"] = "skipped"
        await self._verify_new(job, tasks)
        await self._report(job)
        job["stats"] = self._stats(jid, tasks)
        job.update(status="stopped" if job.get("stop") == "now" else "finished", phase="finished", ended=now())
        self.save(job, tasks)
        self.backup(job, final=True)
        sync = self.hub.drive.sync
        where = f" Copied to the Hugging Face dataset {sync.state.get('repo') or 'sabha-drive'} under desk/{jid}/." if sync.token() else ""
        try:
            await asyncio.to_thread(self.hub.notifier.send, "desk", f"Desk job finished: {job['title']}",
                                    f"{job['stats'].get('verified', 0)} verified findings, {job['stats'].get('artifacts', 0)} files built.{where}")
        except Exception:
            pass

    def _stats(self, jid: str, tasks: list[dict]) -> dict:
        fs = self.findings(jid)
        v = [(f.get("check") or {}).get("verdict") for f in fs]
        return {"tasks": len(tasks), "done": sum(t["status"] == "done" for t in tasks),
                "doing": sum(t["status"] == "doing" for t in tasks), "todo": sum(t["status"] == "todo" for t in tasks),
                "failed": sum(t["status"] == "failed" for t in tasks), "findings": len(fs),
                "verified": v.count("verified"), "partial": v.count("partial"), "unverified": v.count("unverified"),
                "artifacts": len(self.artifacts(jid))}


def _short_type(t: str) -> str:
    t = str(t).upper()
    for k, v in (("VARCHAR", "text"), ("DOUBLE", "num"), ("FLOAT", "num"), ("DECIMAL", "num"), ("BIGINT", "int"),
                 ("INT", "int"), ("TIMESTAMP", "time"), ("DATE", "date"), ("BOOL", "bool")):
        if k in t:
            return v
    return t.lower()[:8]


def brief(job: dict) -> dict:
    return {k: job.get(k) for k in ("id", "title", "goal", "files", "mode", "synthesis", "hours", "workers", "created", "started", "ends_at", "until_done",
                                    "ended", "status", "phase", "wave", "understanding", "next", "notes", "error", "stats")}
