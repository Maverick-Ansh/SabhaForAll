"""Shell commands that let an agent work on the drive's files (PROTOCOL.md section 23).

    data                         every table (rows, columns) and document in the drive
    data TABLE                   one table: columns with type, nulls, distinct, min, max, mean; 5 sample rows
    sql "SELECT ..."             run DuckDB SQL; every table is a view by its name. --out out/x.csv|.parquet|.xlsx
                                 saves the whole result, --max N shows N rows (default 40)
    docs                         the documents
    docs search "words"          best matching passages (file, page, text)
    docs read FILE [--page N]    one page of a document (--find WORD jumps to the page that has it)
    finding "headline" --claim "..." [--sql "..."] [--file out/x.png] [--doc FILE:PAGE] [--kind K] [--impact high]
                                 record a finding. The tool runs --sql itself and keeps the real result as the
                                 evidence, so a finding can only carry numbers a query produced.

Environment: SABHA_DRIVE (the drive home, <data>/drive), SABHA_DESK (a desk job's folder: findings go to its
findings.jsonl), SABHA_DESK_TASK (the task this run works on). The hub sets all three for desk work.
Only stdlib + duckdb (+ polars/openpyxl for --out .xlsx).
"""

from __future__ import annotations

import argparse
import difflib
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

SQL_TIMEOUT_S = 180
CELL = 42


def drive_home() -> Path:
    return Path(os.environ.get("SABHA_DRIVE") or Path.cwd() / "drive")


def catalog() -> dict:
    try:
        return json.loads((drive_home() / "catalog.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {"tables": [], "docs": []}


WRITE_SQL = re.compile(r"\b(COPY|EXPORT|ATTACH|DETACH|INSTALL|LOAD|PRAGMA|CREATE|DROP|INSERT|UPDATE|DELETE|ALTER|TRUNCATE|CALL|SET)\b", re.I)


def _duck_mem() -> str:
    """Cap per-process DuckDB RAM so 4 parallel Desk workers never OOM-kill vLLM on a 29 GB Kaggle VM."""
    if os.environ.get("SABHA_DUCKDB_MEM"):
        return os.environ["SABHA_DUCKDB_MEM"]
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("MemTotal:"):
                    gb = int(ln.split()[1]) / (1024 * 1024)
                    return "2GB" if gb <= 36 else "4GB"
    except OSError:
        pass
    return "2GB"


def connect(cat: dict | None = None):
    import duckdb
    cat = cat or catalog()
    con = duckdb.connect()
    con.execute("SET threads=2")
    try:
        con.execute(f"SET memory_limit='{_duck_mem()}'")
    except Exception:
        pass
    for t in cat.get("tables", []):
        con.execute(f'CREATE VIEW "{t["name"]}" AS SELECT * FROM read_parquet(\'{str(t["parquet"]).replace(chr(39), chr(39) * 2)}\')')
    return con


def run_sql(query: str, limit: int = 40, timeout: float = SQL_TIMEOUT_S, cat: dict | None = None) -> dict:
    """Run one read-only query. Returns {columns, rows (at most limit), total, seconds} or {error, hint}."""
    stripped = re.sub(r"--[^\n]*|/\*.*?\*/|'[^']*'", " ", query or "", flags=re.S).strip()
    if WRITE_SQL.search(stripped):
        return {"error": "only read-only SELECT / WITH / DESCRIBE / SUMMARIZE queries are allowed"}
    con = connect(cat)
    timer = threading.Timer(timeout, con.interrupt)
    timer.start()
    t0 = time.time()
    try:
        cur = con.execute(query)
        if cur.description is None:
            return {"columns": [], "rows": [], "total": 0, "seconds": round(time.time() - t0, 2)}
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        total = len(rows)
        if more:  # count without holding the rows: run it again as a count (cheap on Parquet)
            try:
                total = con.execute(f"SELECT count(*) FROM ({query.rstrip().rstrip(';')}) q").fetchone()[0]
            except Exception:
                total = limit + 1
        return {"columns": cols, "rows": [[_val(v) for v in r] for r in rows], "total": int(total),
                "seconds": round(time.time() - t0, 2)}
    except Exception as ex:
        msg = str(ex).split("\n")[0][:400]
        if time.time() - t0 >= timeout - 1:
            msg = f"query stopped after {timeout:.0f} s: aggregate first, or LIMIT"
        return {"error": msg, "hint": _hint(msg, cat or catalog())}
    finally:
        timer.cancel()
        con.close()


def _val(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if math.isnan(v) else (round(v, 6) if abs(v) < 1e15 else v)
    return str(v)


def _hint(msg: str, cat: dict) -> str:
    tables = {t["name"]: t.get("columns", []) for t in cat.get("tables", [])}
    m = re.search(r'(?:column|Referenced column|Table with name|table) "?([^"\s]+)"? (?:not found|does not exist)', msg)
    if not m:
        m = re.search(r'"([^"]+)" not found', msg)
    if m:
        word = m.group(1)
        cols = sorted({c for cs in tables.values() for c in cs})
        near = difflib.get_close_matches(word, list(tables) + cols, n=4, cutoff=0.5)
        if near:
            return "did you mean: " + ", ".join(near) + ' (quote names with spaces: "Net Amount")'
    return "tables: " + ", ".join(tables) if tables else "the drive has no tables yet"


def table_text(res: dict, cell: int = CELL) -> str:
    if "error" in res:
        return f"ERROR: {res['error']}\nhint: {res.get('hint', '')}"
    cols, rows = res["columns"], res["rows"]
    if not cols:
        return f"ok ({res['seconds']} s)"

    def c(v):
        s = "" if v is None else str(v)
        s = s.replace("\n", " ").replace("|", "/")
        return s if len(s) <= cell else s[:cell - 1] + "…"
    lines = ["| " + " | ".join(c(x) for x in cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(c(x) for x in r) + " |" for r in rows]
    shown = len(rows)
    lines.append(f"({res['total']} rows{'' if res['total'] <= shown else f', showing {shown}'}; {res['seconds']} s)")
    return "\n".join(lines)


# ---------------------------------------------------------------- commands


def audit_table(table):
    """Exact row counts, repeated rows and missing values for one ingested sheet."""
    import duckdb
    con = duckdb.connect()
    try:
        con.execute("SET threads=2")
        con.execute(f"SET memory_limit='{_duck_mem()}'")
        con.read_parquet(table["parquet"]).create_view("sheet")
        columns = [c[0] for c in con.execute("DESCRIBE sheet").fetchall()]
        counts = ", ".join('count(*) - count("' + c.replace('"', '""') + '")' for c in columns)
        result = con.execute("SELECT count(*), " + counts + " FROM sheet").fetchone()
        distinct = con.execute("SELECT count(*) FROM (SELECT DISTINCT * FROM sheet)").fetchone()[0]
        return {"table": table["name"], "sheet": table.get("sheet") or table["name"],
                "rows": result[0], "duplicates": result[0] - distinct,
                "missing": {c: n for c, n in zip(columns, result[1:]) if n}}
    finally:
        con.close()


def cmd_data(args) -> int:
    cat = catalog()
    if args.table:
        t = next((t for t in cat["tables"] if t["name"] == args.table), None)
        if t is None:
            near = difflib.get_close_matches(args.table, [t["name"] for t in cat["tables"]], n=3)
            print(f"no table {args.table!r}." + (f" did you mean: {', '.join(near)}" if near else ""))
            return 1
        if args.audit:
            print(json.dumps(audit_table(t), ensure_ascii=False))
            return 0
        prof = _profile_of(t)
        print(f"table {t['name']}  ({t['rows']:,} rows, from {t['file']}{' sheet ' + t['sheet'] if t.get('sheet') else ''})")
        print("| column | type | nulls % | distinct | min | max | mean |\n|---|---|---|---|---|---|---|")
        for col in prof.get("columns", []):
            print(f"| {col['name']} | {col.get('type', '')} | {col.get('nulls', '')} | {col.get('distinct', '')} | "
                  f"{col.get('min', '')} | {col.get('max', '')} | {col.get('mean', '')} |")
        print(table_text(run_sql(f'SELECT * FROM "{t["name"]}" LIMIT 5', 5, cat=cat), 24))
        return 0
    if not cat["tables"] and not cat["docs"]:
        print("The drive is empty. Files the person uploads (Desk tab) appear here.")
        return 0
    if cat["tables"]:
        print("TABLES (query them with sql; quote names that have spaces):")
        for t in cat["tables"]:
            cols = ", ".join(t["columns"][:14]) + (" …" if len(t["columns"]) > 14 else "")
            print(f"  {t['name']}  {t['rows']:,} rows  [{cols}]  <- {t['file']}{' / ' + t['sheet'] if t.get('sheet') else ''}")
    if cat["docs"]:
        print("DOCUMENTS (docs search / docs read):")
        for d in cat["docs"]:
            print(f"  {d['file']}  {d['pages']} pages")
    return 0


def _profile_of(t: dict) -> dict:
    try:
        idx = json.loads((drive_home() / "index.json").read_text("utf-8"))
        for e in idx.get("files", []):
            for tt in e.get("tables", []):
                if tt["name"] == t["name"]:
                    return tt
    except (OSError, ValueError):
        pass
    return {}


def cmd_sql(args) -> int:
    query = " ".join(args.query).strip()
    if not query:
        print("usage: sql \"SELECT ...\"")
        return 2
    res = run_sql(query, args.max)
    print(table_text(res))
    if "error" in res:
        return 1
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        con = connect()
        try:
            q = query.rstrip().rstrip(";")
            if out.suffix == ".parquet":
                con.execute(f"COPY ({q}) TO '{out}' (FORMAT parquet)")
            elif out.suffix in (".xlsx", ".xls"):
                df = con.execute(q).pl()
                df.write_excel(str(out)) if hasattr(df, "write_excel") else df.to_pandas().to_excel(out, index=False)
            else:
                con.execute(f"COPY ({q}) TO '{out}' (HEADER, DELIMITER ',')")
        except Exception as ex:
            print(f"could not save {out}: {ex}")
            return 1
        finally:
            con.close()
        print(f"saved {res['total']} rows to {out}")
    return 0


def _pages(doc: dict) -> list[dict]:
    try:
        return json.loads(Path(doc["text"]).read_text("utf-8"))
    except (OSError, ValueError):
        return []


def _find_doc(name: str, cat: dict) -> dict | None:
    docs = cat.get("docs", [])
    for d in docs:
        if d["file"] == name:
            return d
    low = name.lower()
    hits = [d for d in docs if low in d["file"].lower()]
    return hits[0] if len(hits) == 1 else None


WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


def search_docs(query: str, cat: dict, only: str = "", k: int = 6) -> list[dict]:
    """BM25 over ~900-character passages of every document."""
    chunks = []
    for d in cat.get("docs", []):
        if only and only.lower() not in d["file"].lower():
            continue
        for p in _pages(d):
            text = p.get("text", "")
            for i in range(0, max(len(text), 1), 800):
                chunks.append((d["file"], p["n"], text[i:i + 900]))
    if not chunks:
        return []
    q = [w for w in WORD.findall(query.lower()) if len(w) > 1]
    toks = [WORD.findall(c[2].lower()) for c in chunks]
    n = len(chunks)
    avg = sum(len(t) for t in toks) / n or 1
    df = {w: sum(1 for t in toks if w in t) for w in set(q)}
    scored = []
    for (f, page, text), t in zip(chunks, toks):
        s = 0.0
        for w in q:
            tf = t.count(w)
            if tf:
                idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * len(t) / avg))
        if s > 0:
            scored.append((s, f, page, text))
    scored.sort(key=lambda x: -x[0])
    return [{"file": f, "page": page, "score": round(s, 2), "text": " ".join(text.split())} for s, f, page, text in scored[:k]]


def cmd_docs(args) -> int:
    cat = catalog()
    if args.action is None:
        for d in cat.get("docs", []):
            print(f"{d['file']}  {d['pages']} pages")
        if not cat.get("docs"):
            print("no documents in the drive")
        return 0
    if args.action == "search":
        hits = search_docs(" ".join(args.rest), cat, args.file or "")
        for h in hits:
            print(f"[{h['file']} p.{h['page']}] {h['text'][:700]}\n")
        if not hits:
            print("no passage matches; try other words")
        return 0
    if args.action == "read":
        if not args.rest:
            print("usage: docs read FILE [--page N] [--find WORD]")
            return 2
        d = _find_doc(" ".join(args.rest), cat)
        if d is None:
            print("no such document; run: docs")
            return 1
        pages = _pages(d)
        n = args.page or 1
        if args.find:
            w = args.find.lower()
            n = next((p["n"] for p in pages if w in p.get("text", "").lower()), n)
        p = next((p for p in pages if p["n"] == n), None)
        if p is None:
            print(f"{d['file']} has pages 1..{len(pages)}")
            return 1
        print(f"{d['file']}  page {n} of {len(pages)}\n")
        print(p["text"][:6000])
        return 0
    print("usage: docs [search WORDS | read FILE --page N]")
    return 2


def sign(key: str, f: dict) -> str:
    """The finding command's signature over what a finding claims and the query it rests on. A record an agent
    writes into findings.jsonl by hand (seen: a made-up result {"rows": 25}) has none and is never verified."""
    import hashlib
    import hmac
    q = "|".join(str(e.get("query") or e.get("path") or e.get("file") or "") for e in f.get("evidence") or [] if isinstance(e, dict))
    msg = f"{f.get('id')}|{f.get('task')}|{f.get('headline')}|{f.get('claim')}|{q}"
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()[:24]


def cmd_finding(args) -> int:
    desk = os.environ.get("SABHA_DESK", "")
    home = Path(desk) if desk else drive_home()
    claim = (args.claim or "").strip()
    head = " ".join(args.headline).strip()
    if not head or not claim:
        print('usage: finding "headline" --claim "what you found, with the numbers" --sql "the query that shows it"')
        return 2
    # seen on the box: --claim "... $2,027.25" in double quotes; the shell turned $2 into nothing -> ",027.25"
    hurt = re.search(r"(?:^|[\s(])([,.]\d{3}(?:[.,]\d+)?)", claim + " " + head)
    if hurt:
        print(f"NOT RECORDED: the text has {hurt.group(1)!r}, a number whose start was eaten: the shell expands $1, $2 ... inside "
              "double quotes. Put the headline and claim in SINGLE quotes (--claim 'Total is $2,027.25'), or write money "
              "without the $ sign (2,027.25 USD). Then record again.")
        return 2
    evidence = []
    if args.sql:
        res = run_sql(args.sql, 20)
        if "error" in res:
            print(f"NOT RECORDED: the --sql query fails: {res['error']}\nhint: {res.get('hint', '')}\nFix the query, then record again.")
            return 1
        evidence.append({"kind": "sql", "query": args.sql.strip(), "result": res})
    for f in args.file or []:
        p = Path(f)
        if not p.exists():
            print(f"NOT RECORDED: {f} does not exist (paths are relative to your workspace)")
            return 1
        evidence.append({"kind": "file", "path": str(p.resolve()), "rel": f, "bytes": p.stat().st_size})
    for d in args.doc or []:
        file, _, page = d.rpartition(":")
        evidence.append({"kind": "doc", "file": file or d, "page": int(page) if page.isdigit() else 0,
                         "quote": (args.quote or "")[:400]})
    if not evidence:
        print("NOT RECORDED: give evidence: --sql \"query\" (best), --file out/x.csv, or --doc FILE:PAGE --quote \"...\"")
        return 1
    fid = "F" + secrets.token_hex(3)
    rec = {"id": fid, "ts": round(time.time(), 3), "task": os.environ.get("SABHA_DESK_TASK", ""),
           "headline": head[:200], "claim": claim[:2000], "kind": args.kind or "insight",
           "impact": args.impact or "medium", "evidence": evidence}
    key = os.environ.get("SABHA_DESK_KEY", "")
    if not key and desk:  # dsh drops env vars whose names look like secrets (*KEY*): the hub also leaves it in the job folder
        try:
            key = (Path(desk) / ".seal").read_text("utf-8").strip()
        except OSError:
            key = ""
    if key:  # the hub checks this: a record written into the file by hand has no valid signature
        rec["sig"] = sign(key, rec)
    home.mkdir(parents=True, exist_ok=True)
    with open(home / "findings.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    print(f"recorded {fid}: {head[:80]}")
    if evidence and evidence[0]["kind"] == "sql":
        print(table_text(evidence[0]["result"], 24))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(__doc__)
        return 2
    sub, rest = argv[0], argv[1:]
    if sub == "data":
        p = argparse.ArgumentParser(prog="data")
        p.add_argument("table", nargs="?")
        p.add_argument("--audit", action="store_true", help="exact duplicate rows and nulls per column")
        return cmd_data(p.parse_args(rest))
    if sub == "sql":
        p = argparse.ArgumentParser(prog="sql")
        p.add_argument("query", nargs="*")
        p.add_argument("--out", default="")
        p.add_argument("--max", type=int, default=40)
        return cmd_sql(p.parse_args(rest))
    if sub == "docs":
        p = argparse.ArgumentParser(prog="docs")
        p.add_argument("action", nargs="?", choices=["search", "read"])
        p.add_argument("rest", nargs="*")
        p.add_argument("--page", type=int, default=0)
        p.add_argument("--find", default="")
        p.add_argument("--file", default="")
        return cmd_docs(p.parse_args(rest))
    if sub == "finding":
        p = argparse.ArgumentParser(prog="finding")
        p.add_argument("headline", nargs="*")
        p.add_argument("--claim", default="")
        p.add_argument("--sql", default="")
        p.add_argument("--file", action="append")
        p.add_argument("--doc", action="append")
        p.add_argument("--quote", default="")
        p.add_argument("--kind", default="insight",
                       choices=["insight", "anomaly", "risk", "data-quality", "answer", "artifact", "forecast", "recommendation"])
        p.add_argument("--impact", default="medium", choices=["high", "medium", "low"])
        return cmd_finding(p.parse_args(rest))
    print(f"unknown command {sub}\n{__doc__}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
