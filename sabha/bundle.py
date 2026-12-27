"""Portable offline `.sabha` bundle builder & inspector.

A `.sabha` file is a standard ZIP archive (MIME `application/vnd.sabha+zip`)
designed for 100% offline reading on the Sabha Pocket Android app (or archival):

1. Paper / Study bundle (`kind == "study"`):
   - `manifest.json`  — schema v1 metadata, counts, timestamps, has_pdf
   - `study.json`     — study metadata & Atlas / Vernier / Horizon / Lantern guides
   - `paper.json`     — sections, paragraphs, equations, figure metadata, page sizes
   - `explains.json`  — pre-computed Lantern paragraph/equation/figure explanations
   - `regions.json`   — saved yellow-spotlight region explanations (diagrams/OCR)
   - `source.pdf`     — original untouched PDF (stored uncompressed for fast unpack)
   - `assets/<name>`  — extracted figures, equation crops, and spotlight crops

2. Code Codex bundle (`kind == "codex"`):
   - `manifest.json`  — schema v1 metadata, repo/file/block/explanation counts
   - `artifact.json`  — full Codex artifact (all files/cells including `.ipynb`
                        markdown & rich outputs, Vyakhya `line_explanations`,
                        Rachana `blocks`, `sub_blocks`, `multiblocks`, `relations`,
                        `architecture`, `notes`, `seen`, `page_marks`)
"""

from __future__ import annotations

import io
import json
import re
import time
import zipfile
from pathlib import Path
from typing import Any

from . import study_docs

BUNDLE_VERSION = 1
MIME_SABHA = "application/vnd.sabha+zip"

_UNCOMPRESSIBLE_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".zip", ".gz"}


def safe_bundle_filename(title: str, fallback: str, suffix: str = "") -> str:
    base = re.sub(r"[^A-Za-z0-9._\-]+", "_", (title or "").strip()).strip("._-")
    if not base:
        base = re.sub(r"[^A-Za-z0-9._\-]+", "_", (fallback or "sabha").strip()).strip("._-") or "sabha"
    base = base[:72].rstrip("._-") or "sabha"
    if suffix:
        base = f"{base}-{suffix}"
    return f"{base}.sabha"


def _write_json(zf: zipfile.ZipFile, arcname: str, payload: Any) -> None:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    zf.writestr(arcname, raw, compress_type=zipfile.ZIP_DEFLATED)


def _write_file(zf: zipfile.ZipFile, path: Path, arcname: str) -> int:
    if not path.is_file():
        return 0
    ctype = zipfile.ZIP_STORED if path.suffix.lower() in _UNCOMPRESSIBLE_EXTS else zipfile.ZIP_DEFLATED
    zf.write(path, arcname=arcname, compress_type=ctype)
    return path.stat().st_size


def build_study_bundle(
    st: dict,
    paper: dict,
    explains: dict,
    regions: list[dict],
    study_dir: Path,
) -> bytes:
    """Pack a Sabha Study (original PDF + Lantern explanations + Guides + Assets) into a `.sabha` ZIP."""
    buf = io.BytesIO()
    pdf_path = study_dir / "source.pdf"
    has_pdf = pdf_path.is_file()
    paras = paper.get("paras") or []
    readable = sum(1 for p in paras if p.get("kind") in ("p", "eq", "fig"))
    explained_n = len(explains or {})
    regions_n = len(regions or [])

    guide_states = {
        g: (v or {}).get("state", "off")
        for g, v in (st.get("guides") or {}).items()
    }
    pmeta = st.get("paper") or {}
    title = pmeta.get("title") or paper.get("title") or st.get("title") or st.get("id") or "Paper"
    authors = pmeta.get("authors") or paper.get("authors") or []

    assets_written: list[str] = []
    with zipfile.ZipFile(buf, "w", allowZip64=True) as zf:
        if has_pdf:
            _write_file(zf, pdf_path, "source.pdf")

        assets_dir = study_dir / "assets"
        if assets_dir.is_dir():
            for af in sorted(assets_dir.iterdir()):
                if not af.is_file() or not study_docs.ASSET_NAME_RE.fullmatch(af.name):
                    continue
                _write_file(zf, af, f"assets/{af.name}")
                assets_written.append(af.name)

        manifest = {
            "format": "sabha",
            "version": BUNDLE_VERSION,
            "kind": "study",
            "id": st.get("id") or "",
            "title": str(title)[:240],
            "subtitle": ", ".join(str(a) for a in authors[:4]) if authors else (st.get("source") or ""),
            "created_ts": st.get("created_ts") or time.time(),
            "exported_ts": time.time(),
            "has_pdf": has_pdf,
            "stats": {
                "pages": int(paper.get("page_count") or pmeta.get("page_count") or 0),
                "paras": readable,
                "sections": len(paper.get("sections") or []),
                "figures": int(paper.get("n_figures") or pmeta.get("n_figures") or 0),
                "equations": int(paper.get("n_equations") or pmeta.get("n_equations") or 0),
                "explained": explained_n,
                "regions": regions_n,
                "assets": len(assets_written),
            },
            "guides": guide_states,
        }
        _write_json(zf, "manifest.json", manifest)
        _write_json(zf, "study.json", st)
        _write_json(zf, "paper.json", paper)
        _write_json(zf, "explains.json", explains or {})
        _write_json(zf, "regions.json", regions or [])

    return buf.getvalue()


def build_codex_bundle(art: dict) -> bytes:
    """Pack a Sabha Code Codex (code/ipynb + Vyakhya line-by-line + Rachana blocks + SeeEverything) into `.sabha`."""
    buf = io.BytesIO()
    doc = art.get("doc") or art.get("document") or {}
    repo = doc.get("repo") or art.get("repo") or {}
    cells = doc.get("cells") or []
    files = repo.get("files") or doc.get("files") or []
    stats = doc.get("stats") or {}
    lex = art.get("line_explanations") or {}
    blocks = art.get("blocks") or []
    mbs = art.get("multiblocks") or []
    rels = art.get("relations") or []
    notes = art.get("notes") or []

    # `line_explanations` is keyed by global line number (`{"53": {"short": ..., "detail": ...}}`),
    # or nested in legacy test payloads (`{"cell": {"1": "..."}}`).
    explained_lines = 0
    for val in lex.values():
        if isinstance(val, dict) and ("short" in val or "detail" in val or "explanation" in val or "text" in val):
            explained_lines += 1
        elif isinstance(val, dict):
            explained_lines += len(val)
        elif isinstance(val, str) and val.strip():
            explained_lines += 1

    repo_full = (
        f"{repo.get('owner')}/{repo.get('repo')}"
        if repo.get("owner") and repo.get("repo")
        else (repo.get("full_name") or "")
    )
    title = art.get("title") or repo_full or doc.get("title") or doc.get("filename") or art.get("id") or "Code Codex"
    subtitle = repo_full or doc.get("title") or doc.get("filename") or doc.get("source_type") or ""

    manifest = {
        "format": "sabha",
        "version": BUNDLE_VERSION,
        "kind": "codex",
        "id": art.get("id") or "",
        "title": str(title)[:240],
        "subtitle": str(subtitle)[:240],
        "created_ts": art.get("created") or art.get("created_ts") or time.time(),
        "exported_ts": time.time(),
        "has_pdf": False,
        "stats": {
            "files": len(files) or int(stats.get("files") or 0),
            "cells": len(cells) or int(stats.get("cells") or 0),
            "lines": int(stats.get("total_lines") or stats.get("lines") or 0),
            "explained_lines": explained_lines,
            "blocks": len(blocks),
            "multiblocks": len(mbs),
            "relations": len(rels),
            "notes": len(notes),
            "kind": doc.get("source_type") or doc.get("kind") or ("repo" if repo else "code"),
        },
    }

    with zipfile.ZipFile(buf, "w", allowZip64=True) as zf:
        _write_json(zf, "manifest.json", manifest)
        _write_json(zf, "artifact.json", art)

    return buf.getvalue()


def inspect_bundle(data: bytes) -> dict:
    """Validate and inspect a `.sabha` archive; returns parsed `manifest` + member list."""
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names = zf.namelist()
        if "manifest.json" not in names:
            raise ValueError("Not a valid .sabha archive: missing manifest.json")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        if manifest.get("format") != "sabha":
            raise ValueError("Not a valid .sabha archive: wrong format tag")
        kind = manifest.get("kind")
        if kind == "study":
            for req in ("study.json", "paper.json", "explains.json"):
                if req not in names:
                    raise ValueError(f"Study bundle missing {req}")
        elif kind == "codex":
            if "artifact.json" not in names:
                raise ValueError("Codex bundle missing artifact.json")
        else:
            raise ValueError(f"Unknown .sabha bundle kind: {kind!r}")
        return {"manifest": manifest, "members": names}
