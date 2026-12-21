"""The drive: files the agents can work on, kept on the box and mirrored to free cloud storage.

Layout under <data>/drive/ (PROTOCOL.md section 23):

    files/            the person's files, as uploaded (Excel, CSV, PDF, Word, PowerPoint, text...)
    files/.part/      uploads still arriving (the app sends 4 MB chunks: a tunnel caps one request)
    cache/            what the agents read: one Parquet file per table, <file>.pages.json per document
    index.json        one entry per file: kind, size, where it lives, ingest status, tables, pages
    catalog.json      the same, flattened for the agent tools (sabha/desktools.py reads only this)

Ingest turns every table into Parquet (a million-row sheet becomes one DuckDB-readable file) and every
document into pages of text. Kaggle datasets attached to the notebook (/kaggle/input) show up as read-only
files without being copied.

Cloud copy: a private Hugging Face dataset (free, large files fine). The repo is `drive_repo` in settings,
else <hf user>/sabha-drive, created on first use. Every upload is pushed there and every new box pulls what
it lacks, so files outlive the box, and a person can also drop files into that dataset from the HF website
or a phone. Needs a Hugging Face token with write access (HF_TOKEN secret or the profile panel).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from .util import ApiError, atomic_write_json

log = logging.getLogger("sabha.drive")
_HF_IMPORT_LOCK = threading.Lock()

TABLE_EXT = {".csv", ".tsv", ".xlsx", ".xlsm", ".xls", ".xlsb", ".ods", ".parquet", ".json", ".jsonl", ".ndjson"}
DOC_EXT = {".pdf", ".docx", ".pptx", ".md", ".txt", ".html", ".htm", ".rtf"}
NAME_BAD = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')  # control characters and what Windows, URLs or paths forbid
MAX_FILE = 4 * 2**30  # 4 GB per file
PAGE_CHARS = 3000  # text files and Word documents are cut into "pages" of about this size
KAGGLE_INPUT = Path("/kaggle/input")
HF_DIR = "files"  # folder inside the dataset repo
MIRROR_MAX_BYTES = 50 * 2**20  # mirror(): a bigger output file stays on the box


def clean_name(name: str) -> str:
    """A safe flat file name: no folders, no control or path characters, at most 120 characters.

    Letters of every script stay (a Hindi or Tamil file keeps its name; it used to collapse to "(_).txt",
    so two such files collided), and the name is NFC-normalised so the same name typed on two
    systems is one file."""
    import unicodedata

    base = os.path.basename(unicodedata.normalize("NFC", str(name or "")).replace("\\", "/")).strip()
    base = NAME_BAD.sub("_", base).strip(" ._") or "file"
    stem, ext = os.path.splitext(base)
    return (stem[:110] + ext[:10]) if len(base) > 120 else base


def read_error(ex: Exception) -> str:
    """What a person sees when a file cannot be read: the likely cause first, the parser's words after."""
    detail = f"{type(ex).__name__}: {ex}"
    low = detail.lower()
    if "password" in low or "encrypt" in low:
        lead = "This file is password-protected. Remove the password and upload it again."
    elif any(k in low for k in ("stream has ended", "eof", "truncat", "badzipfile", "not a zip", "invalid", "corrupt", "unexpected end")):
        lead = "This file looks damaged or incomplete. Open it on your computer, save a fresh copy and upload that."
    else:
        lead = "Desk could not read this file."
    return f"{lead} ({detail})"[:400]


def kind_of(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return "table" if ext in TABLE_EXT else "doc" if ext in DOC_EXT else "other"


def slug(s: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(s).lower()).strip("_")[:limit].strip("_") or "t"
    return ("t_" + s) if s[0].isdigit() else s


def _now() -> float:
    return round(time.time(), 3)


class Drive:
    def __init__(self, data_dir: Path, settings=None):
        self.home = Path(data_dir) / "drive"
        self.files = self.home / "files"
        self.cache = self.home / "cache"
        self.parts = self.files / ".part"
        for d in (self.files, self.cache, self.parts):
            d.mkdir(parents=True, exist_ok=True)
        self.settings = settings
        self.lock = threading.RLock()
        self.index: dict[str, dict] = self._read_index()
        self.queue: list[str] = []
        self.qcond = threading.Condition(self.lock)
        self.sync = HFSync(self)
        self.listeners: list = []  # callables(entry) told when an entry changes (the hub turns them into events)
        self._worker = threading.Thread(target=self._ingest_loop, name="drive-ingest", daemon=True)
        self._worker.start()
        self._scan_local()
        self._scan_kaggle()

    # ------------------------------------------------------------ index

    def _read_index(self) -> dict:
        try:
            d = json.loads((self.home / "index.json").read_text("utf-8"))
            return {e["name"]: e for e in d.get("files", []) if isinstance(e, dict) and e.get("name")}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        with self.lock:
            files = sorted(self.index.values(), key=lambda e: -float(e.get("added") or 0))
            atomic_write_json(self.home / "index.json", {"files": files}, indent=1)
            cat = {"drive": str(self.home), "tables": [], "docs": []}
            for e in files:
                if e.get("status") != "ready":
                    continue
                for t in e.get("tables", []):
                    cat["tables"].append({"name": t["name"], "file": e["name"], "sheet": t.get("sheet", ""),
                                          "parquet": t["parquet"], "rows": t.get("rows", 0),
                                          "columns": [c["name"] for c in t.get("columns", [])]})
                if e.get("pages"):
                    cat["docs"].append({"file": e["name"], "pages": e["pages"], "text": e.get("text_path", "")})
            atomic_write_json(self.home / "catalog.json", cat)

    def _changed(self, e: dict) -> None:
        self._save()
        for fn in list(self.listeners):
            try:
                fn(public(e))
            except Exception:  # a listener must never break ingest
                log.exception("drive listener")

    def path_of(self, e: dict) -> Path:
        return Path(e["path"]) if e.get("source") == "kaggle" else self.files / e["name"]

    def get(self, name: str) -> dict:
        e = self.index.get(name)
        if e is None:
            raise ApiError(404, "no such file in the drive")
        return e

    def list(self) -> dict:
        with self.lock:
            files = [public(e) for e in sorted(self.index.values(), key=lambda e: -float(e.get("added") or 0))]
        total = sum(int(e.get("size") or 0) for e in files if e.get("source") != "kaggle")
        return {"files": files, "bytes": total, "sync": self.sync.status(), "queue": list(self.queue)}

    def _add(self, name: str, source: str, path: str = "", size: int | None = None) -> dict:
        with self.lock:
            e = self.index.get(name) or {"name": name, "added": _now()}
            p = Path(path) if path else self.files / name
            e.update({"kind": kind_of(name), "ext": os.path.splitext(name)[1].lower(), "source": source,
                      "size": size if size is not None else (p.stat().st_size if p.exists() else 0),
                      "mtime": p.stat().st_mtime if p.exists() else 0, "status": "new", "error": ""})
            if path:
                e["path"] = path
            self.index[name] = e
            self.queue_ingest(name)
            return e

    def _scan_local(self) -> None:
        """Files already in files/ (an earlier hub on this box) that the index lacks or that changed."""
        for p in self.files.iterdir():
            if not p.is_file() or p.name.startswith("."):
                continue
            e = self.index.get(p.name)
            if e is None or e.get("mtime") != p.stat().st_mtime or e.get("status") in ("new", "ingesting") or (
                e.get("text_path") and (not Path(e["text_path"]).exists() or not e.get("text_id"))
            ):
                self._add(p.name, (e or {}).get("source", "box"))
        for name in [n for n, e in self.index.items() if e.get("source") != "kaggle" and not (self.files / n).exists()
                     and e.get("source") != "cloud"]:
            self.index.pop(name, None)
        self._save()

    def _scan_kaggle(self) -> None:
        if not KAGGLE_INPUT.is_dir():
            return
        n = 0
        for root, _dirs, names in os.walk(KAGGLE_INPUT):
            for fn in names:
                if kind_of(fn) == "other":
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, KAGGLE_INPUT).replace(os.sep, "__")
                name = clean_name("kaggle__" + rel)
                e = self.index.get(name)
                if e is None or e.get("mtime") != os.path.getmtime(full):
                    self._add(name, "kaggle", full)
                n += 1
                if n >= 500:
                    return

    # ------------------------------------------------------------ uploads

    def put_chunk(self, name: str, offset: int, total: int, data: bytes, *, create_only: bool = False, upload_id: str = "") -> dict:
        """Write one chunk of an upload. The last chunk moves the file in and starts ingest and the cloud push."""
        name = clean_name(name)
        if total <= 0 or total > MAX_FILE:
            raise ApiError(400, f"file size must be 1 byte to {MAX_FILE // 2**30} GB")
        if offset < 0 or offset + len(data) > total:
            raise ApiError(400, "chunk outside the file")
        if create_only and not re.fullmatch(r"[a-zA-Z0-9-]{8,64}", upload_id):
            raise ApiError(400, "invalid upload ID")
        part = self.parts / (name + ("." + upload_id if create_only else "") + ".part")
        with self.lock:
            if create_only and (name in self.index or (self.files / name).exists()):
                part.unlink(missing_ok=True)
                raise ApiError(409, f"{name} already exists. Rename the file to keep both.")
            if offset == 0:
                part.write_bytes(b"")
            elif not part.exists() or part.stat().st_size != offset:
                have = part.stat().st_size if part.exists() else 0
                raise ApiError(409, f"expected offset {have}")
            with open(part, "ab") as fh:
                fh.write(data)
            got = part.stat().st_size
            if got < total:
                return {"name": name, "received": got, "total": total, "done": False}
            os.replace(part, self.files / name)
            e = self._add(name, "box")
        self.sync.push_later(name)
        self._changed(e)
        return {"name": name, "received": total, "total": total, "done": True, "file": public(e)}

    def put_file(self, src: Path, name: str | None = None, push: bool = True) -> dict:
        """Copy a file from the box into the drive (an agent's output, a pulled cloud file)."""
        name = clean_name(name or src.name)
        dst = self.files / name
        if Path(src).resolve() != dst.resolve():
            shutil.copyfile(src, dst)
        e = self._add(name, "box")
        if push:
            self.sync.push_later(name)
        self._changed(e)
        return public(e)

    def delete(self, name: str) -> None:
        e = self.get(name)
        if e.get("source") == "kaggle":
            raise ApiError(400, "this file belongs to a Kaggle dataset attached to the notebook: detach it there")
        with self.lock:
            self.index.pop(name, None)
            self._clear_cache(e)
            (self.files / name).unlink(missing_ok=True)
        if e.get("synced"):
            self.sync.delete_later(name)
        self._save()
        for fn in list(self.listeners):
            fn({"name": name, "removed": True})

    # ------------------------------------------------------------ ingest

    def queue_ingest(self, name: str) -> None:
        with self.qcond:
            if name not in self.queue:
                self.queue.append(name)
            self.qcond.notify()

    def _ingest_loop(self) -> None:
        while True:
            with self.qcond:
                while not self.queue:
                    self.qcond.wait()
                name = self.queue.pop(0)
                e = self.index.get(name)
            if e is None:
                continue
            e["status"], e["error"] = "ingesting", ""
            self._changed(e)
            t0 = time.time()
            try:
                self._ingest(e)
                e["status"] = "ready"
            except Exception as ex:  # a bad file must not stop the queue
                log.exception("ingest %s", name)
                e["status"], e["error"] = "failed", read_error(ex)
            e["ingest_s"] = round(time.time() - t0, 1)
            self._changed(e)

    def _clear_cache(self, e: dict) -> None:
        paths = [e.get("text_path"), *(t.get("parquet") for t in e.get("tables", []))]
        for path in paths:
            if path and Path(path).parent.resolve() == self.cache.resolve():
                Path(path).unlink(missing_ok=True)

    def _ingest(self, e: dict) -> None:
        src = self.path_of(e)
        stem = slug(Path(e["name"]).stem, 60)
        self._clear_cache(e)
        e.pop("warning", None)
        e["tables"], e["pages"], e["text_path"] = [], 0, ""
        ext = e["ext"]
        if ext in (".csv", ".tsv"):
            self._table_duck(e, src, stem, f"read_csv('{_q(src)}', auto_detect=true, sample_size=200000, "
                                             f"ignore_errors=true, null_padding=true{', delim=chr(9)' if ext == '.tsv' else ''})")
        elif ext in (".json", ".jsonl", ".ndjson"):
            self._table_duck(e, src, stem, f"read_json_auto('{_q(src)}')")
        elif ext == ".parquet":
            self._table_duck(e, src, stem, f"read_parquet('{_q(src)}')")
        elif ext in (".xlsx", ".xlsm", ".xls", ".xlsb", ".ods"):
            self._excel(e, src, stem)
        elif ext == ".pdf":
            self._pages(e, stem, _pdf_pages(src, e))
        elif ext == ".docx":
            pages, tables = _docx(src)
            self._pages(e, stem, pages)
            for i, rows in enumerate(tables, 1):
                self._table_rows(e, stem, f"table {i}", rows)
        elif ext == ".pptx":
            self._pages(e, stem, _pptx_pages(src))
        else:
            self._pages(e, stem, _cut(document_text(src)))
        unique_tables(self.index, e)

    def _parquet_path(self, e: dict, name: str) -> Path:
        key = hashlib.sha256(e["name"].encode()).hexdigest()[:20]
        return self.cache / f"{key}-{name}.parquet"

    def _table_name(self, e: dict, stem: str, sheet: str) -> str:
        return stem if not sheet else f"{stem}__{slug(sheet, 30)}"

    def _table_duck(self, e: dict, src: Path, stem: str, reader: str, sheet: str = "") -> None:
        import duckdb
        name = self._table_name(e, stem, sheet)
        out = self._parquet_path(e, name)
        con = duckdb.connect()
        try:
            con.execute("SET threads=2")
            if e["ext"] == ".parquet":
                out = src  # read in place
            else:
                con.execute(f"COPY (SELECT * FROM {reader}) TO '{_q(out)}' (FORMAT parquet, COMPRESSION zstd)")
            e["tables"].append(profile(con, name, out, sheet))
        finally:
            con.close()

    def _excel(self, e: dict, src: Path, stem: str) -> None:
        sheets = read_excel(src)
        multi = len(sheets) > 1
        for sheet, df in sheets:
            if df is None or df.shape[0] == 0 or df.shape[1] == 0:
                continue
            name = self._table_name(e, stem, sheet if multi else "")
            out = self._parquet_path(e, name)
            df.write_parquet(out, compression="zstd")
            import duckdb
            con = duckdb.connect()
            try:
                e["tables"].append(profile(con, name, out, sheet))
            finally:
                con.close()

    def _table_rows(self, e: dict, stem: str, label: str, rows: list[list[str]]) -> None:
        if len(rows) < 2:
            return
        import polars as pl
        cols = dedupe([str(c).strip() or f"col_{i + 1}" for i, c in enumerate(rows[0])])
        width = len(cols)
        body = [(r + [""] * width)[:width] for r in rows[1:]]
        df = pl.DataFrame({c: [r[i] for r in body] for i, c in enumerate(cols)})
        df = numeric_cast(df)
        name = self._table_name(e, stem, label)
        out = self._parquet_path(e, name)
        df.write_parquet(out)
        import duckdb
        con = duckdb.connect()
        try:
            e["tables"].append(profile(con, name, out, label))
        finally:
            con.close()

    def _pages(self, e: dict, stem: str, pages: list[str]) -> None:
        pages = [p for p in pages]
        e["text_id"] = hashlib.sha256(e["name"].encode()).hexdigest()[:20]
        out = self.cache / f"{stem}-{e['text_id']}.pages.json"
        out.write_text(json.dumps([{"n": i + 1, "text": t} for i, t in enumerate(pages)], ensure_ascii=False), "utf-8")
        e["pages"] = len(pages)
        e["chars"] = sum(len(p) for p in pages)
        e["text_path"] = str(out)
        e["preview"] = " ".join(" ".join(pages[:2]).split())[:400]


# ---------------------------------------------------------------- readers


def _q(p) -> str:
    return str(p).replace("'", "''")


def dedupe(cols: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for c in cols:
        c = re.sub(r"\s+", " ", c).strip()[:60] or "col"
        k = c.lower()
        if k in seen:
            seen[k] += 1
            c = f"{c}_{seen[k]}"
        else:
            seen[k] = 1
        out.append(c)
    return out


def header_row(rows: list[list]) -> int:
    """Index of the header in the first rows of a sheet: financial sheets often open with a title block.
    The header is the first row that is mostly text and about as wide as the rows below it."""
    best, best_score = 0, -1.0
    width = max((sum(1 for v in r if v not in (None, "")) for r in rows), default=0)
    for i, r in enumerate(rows[:20]):
        filled = [v for v in r if v not in (None, "")]
        if not filled:
            continue
        texty = sum(1 for v in filled if isinstance(v, str) and not _numlike(v))
        below = rows[i + 1:i + 6]
        dense = sum(1 for b in below if sum(1 for v in b if v not in (None, "")) >= max(1, len(filled) // 2))
        score = len(filled) / max(width, 1) + texty / max(len(filled), 1) + 0.3 * dense
        if len(filled) >= max(2, width // 2) and score > best_score:
            best, best_score = i, score
    return best


def _numlike(v) -> bool:
    return bool(re.fullmatch(r"[\s$€£₹(+-]*[\d,]*\.?\d+%?\)?\s*", str(v)))


def numeric_cast(df):
    """Text columns that are really numbers ('1,234.50', '(300)', '12%') become floats; the rest stay text."""
    import polars as pl
    out = []
    for c in df.columns:
        s = df[c]
        if s.dtype == pl.Utf8:
            vals = s.drop_nulls().filter(s.drop_nulls().str.strip_chars() != "")
            if len(vals) and vals.head(2000).map_elements(_numlike, return_dtype=pl.Boolean).mean() > 0.95:
                cleaned = (s.str.strip_chars().str.replace_all(r"[,$€£₹\s]", "")
                           .str.replace(r"^\((.*)\)$", "-$1").str.replace(r"%$", ""))
                s = cleaned.cast(pl.Float64, strict=False)
        out.append(s.alias(c))
    return pl.DataFrame(out)


def read_excel(src: Path) -> list[tuple[str, object]]:
    """[(sheet name, polars DataFrame)] for a workbook. fastexcel (Rust, Arrow) reads a million-row sheet in
    seconds; openpyxl is the slow fallback. The header row is found per sheet, columns get unique names, and
    text columns that hold numbers are cast."""
    import polars as pl
    out = []
    try:
        import fastexcel
        reader = fastexcel.read_excel(str(src))
        for sheet in reader.sheet_names:
            head = reader.load_sheet(sheet, header_row=None, n_rows=30).to_polars()
            rows = [list(r) for r in head.iter_rows()]
            if not rows:
                continue
            hr = header_row(rows)
            df = reader.load_sheet(sheet, header_row=hr, dtype_coercion="coerce", schema_sample_rows=5000).to_polars()
            df.columns = dedupe([f"col_{i + 1}" if (not str(c).strip() or str(c).startswith("__UNNAMED__")) else str(c)
                                 for i, c in enumerate(df.columns)])
            df = df.select([c for c in df.columns if df[c].null_count() < df.height])  # drop all-empty columns
            df = numeric_cast(df) if df.height else df
            out.append((sheet, df))
        return out
    except ImportError:
        pass
    import openpyxl  # fallback: read-only streaming, slow on very large sheets
    wb = openpyxl.load_workbook(str(src), read_only=True, data_only=True)
    for ws in wb.worksheets:
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
        if not rows:
            continue
        hr = header_row(rows)
        names = dedupe([str(v) if v not in (None, "") else f"col_{i + 1}" for i, v in enumerate(rows[hr])])
        width = len(names)
        body = [(list(r) + [None] * width)[:width] for r in rows[hr + 1:]]
        cols = {}
        for i, n in enumerate(names):
            vals = [r[i] for r in body]
            kinds = {type(v) for v in vals if v is not None}
            if kinds and kinds <= {int, float}:
                cols[n] = pl.Series(n, [float(v) if v is not None else None for v in vals], dtype=pl.Float64)
            elif len(kinds) == 1 and next(iter(kinds)).__name__ in ("datetime", "date"):
                cols[n] = pl.Series(n, vals)
            else:
                cols[n] = pl.Series(n, [None if v is None else str(v) for v in vals], dtype=pl.Utf8)
        df = pl.DataFrame(list(cols.values()))
        df = df.select([c for c in df.columns if df[c].null_count() < df.height]) if df.height else df
        out.append((ws.title, numeric_cast(df) if df.height else df))
    return out


def profile(con, name: str, parquet: Path, sheet: str = "") -> dict:
    """Rows, columns (type, nulls, distinct, min, max, mean) and a few sample rows of one table, from DuckDB."""
    p = _q(parquet)
    rows = con.execute(f"SELECT count(*) FROM read_parquet('{p}')").fetchone()[0]
    cols = []
    try:
        summ = con.execute(f"SUMMARIZE SELECT * FROM read_parquet('{p}')").fetchall()
        heads = [d[0] for d in con.description]
        for r in summ:
            d = dict(zip(heads, r))
            cols.append({"name": d["column_name"], "type": str(d["column_type"]),
                         "nulls": float(str(d.get("null_percentage") or 0).rstrip("%") or 0),
                         "distinct": int(d.get("approx_unique") or 0),
                         "min": _short(d.get("min")), "max": _short(d.get("max")),
                         "mean": _short(d.get("avg"))})
    except Exception:  # SUMMARIZE refuses some types: fall back to names and types
        for cname, ctype, *_ in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{p}')").fetchall():
            cols.append({"name": cname, "type": str(ctype)})
    sample = [[_short(v, 30) for v in r] for r in con.execute(f"SELECT * FROM read_parquet('{p}') LIMIT 5").fetchall()]
    return {"name": name, "sheet": sheet, "rows": int(rows), "cols": len(cols), "parquet": str(parquet),
            "columns": cols, "sample": sample}


def _short(v, n: int = 40) -> str:
    if v is None:
        return ""
    s = str(v)
    try:
        f = float(s)
        if abs(f) >= 1e-3 and "." in s and len(s) > 12:
            s = f"{f:.6g}"
    except ValueError:
        pass
    return s if len(s) <= n else s[:n - 1] + "…"


def unique_tables(index: dict, e: dict) -> None:
    """Table names must be unique across the drive (they are SQL view names)."""
    taken = {t["name"] for o in index.values() if o is not e for t in o.get("tables", [])}
    for t in e["tables"]:
        base, n = t["name"], 2
        while t["name"] in taken:
            t["name"] = f"{base}_{n}"
            n += 1
        taken.add(t["name"])


def document_text(src: Path) -> str:
    ext = src.suffix.lower()
    text = src.read_text("utf-8", errors="replace")
    if ext in (".html", ".htm"):
        text = re.sub(r"(?s)<(script|style).*?</\1>", " ", text)
        text = re.sub(r"<[^>]+>", " ", text)
    return text


def _cut(text: str) -> list[str]:
    paras, pages, cur = re.split(r"\n\s*\n", text), [], ""
    for p in paras:
        if len(cur) + len(p) > PAGE_CHARS and cur:
            pages.append(cur.strip())
            cur = ""
        offset = 0
        while len(p) - offset > PAGE_CHARS:
            cut = p.rfind(" ", offset + PAGE_CHARS // 2, offset + PAGE_CHARS)
            if cut < 0:
                cut = offset + PAGE_CHARS
            pages.append(p[offset:cut].strip())
            offset = cut
        cur += p[offset:] + "\n\n"
    if cur.strip():
        pages.append(cur.strip())
    return pages or [""]


class _PDFWarnings(logging.Handler):
    """Record partial extraction without leaking parser messages or other jobs' warnings."""
    def __init__(self):
        super().__init__(logging.WARNING)
        self.owner = threading.get_ident()
        self.warned = False

    def emit(self, record):
        if record.thread == self.owner:
            self.warned = True


def _pdf_pages(src: Path, entry=None) -> list[str]:
    from pypdf import PdfReader
    logger = logging.getLogger("pypdf")
    handler = _PDFWarnings()
    logger.addHandler(handler)
    try:
        with src.open("rb") as f:
            pages = [(pg.extract_text() or "").strip() for pg in PdfReader(f).pages]
        if entry is not None and handler.warned:
            entry["warning"] = "PDF parser warning. Some text may be missing. Check the original."
        return pages
    finally:
        logger.removeHandler(handler)


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _docx(src: Path) -> tuple[list[str], list[list[list[str]]]]:
    """Text (cut into pages) and tables of a Word file, from its XML: no extra package needed."""
    with zipfile.ZipFile(src) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(f"{W}body")
    parts, tables = [], []
    for el in (body if body is not None else []):
        if el.tag == f"{W}p":
            t = "".join(x.text or "" for x in el.iter(f"{W}t"))
            if t.strip():
                parts.append(t)
        elif el.tag == f"{W}tbl":
            rows = []
            for tr in el.iter(f"{W}tr"):
                rows.append([" ".join("".join(x.text or "" for x in tc.iter(f"{W}t")).split()) for tc in tr.iter(f"{W}tc")])
            if rows:
                tables.append(rows)
                parts.append("\n".join(" | ".join(r) for r in rows))
    return _cut("\n\n".join(parts)), tables


def _pptx_pages(src: Path) -> list[str]:
    with zipfile.ZipFile(src) as z:
        names = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                       key=lambda n: int(re.findall(r"\d+", n)[-1]))
        return ["\n".join(x.text or "" for x in ET.fromstring(z.read(n)).iter(f"{A}t")).strip() for n in names]


def public(e: dict) -> dict:
    """An index entry for the app: everything but sample rows of very wide tables."""
    out = {k: v for k, v in e.items() if k not in ("path",)}
    out["tables"] = [{k: v for k, v in t.items() if k != "parquet"} for t in e.get("tables", [])]
    return out


# ---------------------------------------------------------------- cloud copy


def _hf_symbols():
    """Import huggingface_hub lazily under a single lock (huggingface_hub 1.x __getattr__ is not thread-safe)."""
    with _HF_IMPORT_LOCK:
        from huggingface_hub import CommitOperationAdd, HfApi, hf_hub_download
        return HfApi, CommitOperationAdd, hf_hub_download


def _hf_delete_op():
    with _HF_IMPORT_LOCK:
        from huggingface_hub import CommitOperationDelete
        return CommitOperationDelete


class HFSync:
    """Mirror drive files to a private Hugging Face dataset. All calls run in background threads."""

    def __init__(self, drive: Drive):
        self.drive = drive
        self.state = {"linked": False, "repo": "", "error": "", "pushing": [], "last": 0.0}
        self.lock = threading.Lock()
        self._api = None
        self._api_token = ""
        self.sent: dict[str, str] = {}  # mirror(): repo path -> signature of what was last copied there

    def token(self) -> str:
        s = self.drive.settings
        return (s.get("hf_token") if s else "") or os.environ.get("HF_TOKEN", "")

    def reset_client(self) -> None:
        self._api = None
        self._api_token = ""
        self.state["linked"] = False
        self.state["error"] = ""

    def repo(self) -> str:
        s = self.drive.settings
        r = (s.get("drive_repo") if s else "") or os.environ.get("SABHA_DRIVE_REPO", "")
        if r:
            return r
        api = self.api()
        return f"{api.whoami()['name']}/sabha-drive" if api else ""

    def api(self):
        tok = self.token()
        if not tok:
            return None
        if self._api is None or self._api_token != tok:
            HfApi, _, _ = _hf_symbols()
            self._api = HfApi(token=tok)
            self._api_token = tok
            self.state["linked"] = False
        return self._api

    def status(self) -> dict:
        d = dict(self.state)
        d["has_token"] = bool(self.token())
        return d

    def _run(self, fn, *a) -> None:
        threading.Thread(target=self._guard, args=(fn, *a), daemon=True).start()

    def _guard(self, fn, *a) -> None:
        try:
            fn(*a)
        except Exception as ex:
            log.warning("drive sync: %s", ex)
            msg = str(ex)
            if "403" in msg or "Forbidden" in msg or "write" in msg.lower():
                msg = "your Hugging Face token cannot write: make one with write access (huggingface.co/settings/tokens)"
            self.state["error"] = msg[:300]

    def link(self) -> dict:
        """Find or create the dataset repo. Runs in the caller's thread (the hub calls it via to_thread)."""
        api = self.api()
        if api is None:
            self.state.update(linked=False, error="no Hugging Face token: add HF_TOKEN (write access) as a secret or in your profile")
            return self.status()
        repo = self.repo()
        api.create_repo(repo, repo_type="dataset", private=True, exist_ok=True)
        self.state.update(linked=True, repo=repo, error="")
        return self.status()

    def push_later(self, name: str) -> None:
        if self.token():
            self._run(self._push, name)

    def _push(self, name: str) -> None:
        with self.lock:
            if not self.state["linked"]:
                self.link()
            e = self.drive.index.get(name)
            if e is None:
                return
            self.state["pushing"].append(name)
            try:
                self.api().upload_file(path_or_fileobj=str(self.drive.files / name), path_in_repo=f"{HF_DIR}/{name}",
                                       repo_id=self.state["repo"], repo_type="dataset",
                                       commit_message=f"sabha drive: add {name}")
                e["synced"] = True
                self.state["last"] = _now()
                self.state["error"] = ""
            finally:
                self.state["pushing"].remove(name)
        self.drive._changed(e)

    def mirror_later(self, items: dict, message: str) -> None:
        """Copy box state (a desk job's report, findings and files; the box's status) to the dataset in ONE commit,
        sending only what changed since the last copy. items: path in the repo -> a local Path, or bytes."""
        if self.token():
            self._run(self.mirror, items, message)

    def mirror(self, items: dict, message: str) -> int:
        _, CommitOperationAdd, _ = _hf_symbols()
        with self.lock:
            if not self.state["linked"]:
                self.link()
            ops, sigs = [], {}
            for dest, src in items.items():
                if isinstance(src, (bytes, bytearray)):
                    sig = hashlib.sha1(src).hexdigest()
                else:
                    try:
                        st = Path(src).stat()
                    except OSError:
                        continue  # not written yet (a job with no report so far)
                    if st.st_size > MIRROR_MAX_BYTES:
                        continue
                    sig = f"{st.st_size}:{st.st_mtime_ns}"
                if self.sent.get(dest) != sig:
                    ops.append(CommitOperationAdd(path_in_repo=dest, path_or_fileobj=bytes(src) if isinstance(src, (bytes, bytearray)) else str(src)))
                    sigs[dest] = sig
            if not ops:
                return 0
            self.api().create_commit(repo_id=self.state["repo"], repo_type="dataset", operations=ops,
                                     commit_message=message[:200])
            self.sent.update(sigs)
            self.state["last"] = _now()
            self.state["error"] = ""
            return len(ops)

    def delete_later(self, name: str) -> None:
        def go():
            with self.lock:
                if not self.state["linked"]:
                    self.link()
                self.api().delete_file(f"{HF_DIR}/{name}", repo_id=self.state["repo"], repo_type="dataset",
                                       commit_message=f"sabha drive: remove {name}")
        self._run(go)

    def delete_paths_later(self, paths: list[str], extra_adds: dict | None = None, message: str = "sabha: remove files") -> None:
        """Delete a set of repo paths (and optionally commit updated index files) in one HF commit."""
        if self.token():
            self._run(self.delete_paths, list(paths), dict(extra_adds or {}), message)

    def delete_paths(self, paths: list[str], extra_adds: dict | None = None, message: str = "sabha: remove files") -> int:
        _, CommitOperationAdd, _ = _hf_symbols()
        CommitOperationDelete = _hf_delete_op()
        with self.lock:
            if not self.state["linked"]:
                self.link()
            api, repo = self.api(), self.state["repo"]
            try:
                existing = set(api.list_repo_files(repo, repo_type="dataset"))
            except Exception:
                existing = set(paths)
            ops = []
            for p in paths:
                if p in existing:
                    ops.append(CommitOperationDelete(path_in_repo=p))
                self.sent.pop(p, None)
            sigs = {}
            for dest, src in (extra_adds or {}).items():
                data = bytes(src) if isinstance(src, (bytes, bytearray)) else Path(src).read_bytes()
                ops.append(CommitOperationAdd(path_in_repo=dest, path_or_fileobj=data))
                sigs[dest] = hashlib.sha1(data).hexdigest()
            if not ops:
                return 0
            api.create_commit(repo_id=repo, repo_type="dataset", operations=ops, commit_message=message[:200])
            self.sent.update(sigs)
            self.state["last"] = _now()
            self.state["error"] = ""
            return len(ops)

    def pull_later(self) -> None:
        if self.token():
            self._run(self.pull)

    def pull(self) -> dict:
        """Download every cloud file this box lacks (a new box, or files dropped on the HF website)."""
        _, _, hf_hub_download = _hf_symbols()
        with self.lock:
            if not self.state["linked"]:
                self.link()
            api, repo = self.api(), self.state["repo"]
            names = [f for f in api.list_repo_files(repo, repo_type="dataset") if f.startswith(HF_DIR + "/")]
        got = []
        for f in names:
            name = clean_name(f[len(HF_DIR) + 1:])
            e = self.drive.index.get(name)
            if e is not None and (self.drive.files / name).exists():
                if not e.get("synced"):
                    e["synced"] = True
                    self.drive._save()
                continue
            path = hf_hub_download(repo, f, repo_type="dataset", token=self.token(),
                                   local_dir=str(self.drive.home / ".hf"))
            shutil.move(path, self.drive.files / name)
            e = self.drive._add(name, "box")
            e["synced"] = True
            self.drive._changed(e)
            got.append(name)
        # and the other way: files uploaded here before a token existed were never pushed (seen on the box)
        in_cloud = {clean_name(f[len(HF_DIR) + 1:]) for f in names}
        pushed = [n for n, e in list(self.drive.index.items())
                  if n not in in_cloud and e.get("source") != "kaggle" and (self.drive.files / n).exists()]
        for n in pushed:
            self.push_later(n)
        self.state["last"] = _now()
        return {"pulled": got, "pushing": pushed, "cloud_files": len(names)}
