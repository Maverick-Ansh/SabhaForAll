"""Extract code cells, lines of code, and execution outputs from PDFs, notebooks, and source files.

Handles:
  - Long monograph / benchmark PDFs with embedded Kaggle / Colab notebook transcripts:
      * Style A: `Cell [04] | id: 3LpSesAhP8jm | type: code` + `Output:`
      * Style B: `Cell 00 • In [2] ...` + `OUT [2] — LIVE EXECUTION OUTPUT`
      * Style C: Jupyter / nbconvert exports (`In [1]:` / `Out[1]:`)
      * Style D: Fenced code blocks (```python ... ```) or heuristic code listings in general PDFs
  - Jupyter notebooks (.ipynb) directly (code cells + preceding markdown heading + execution outputs)
  - Plain source code files (.py, .js, .ts, .c, .cpp, .rs, .go, .sh, .md, etc.)

Strips repeated PDF running headers/footers across pages so code cells spanning page breaks stay intact.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

# ---------------------------------------------------------------- patterns

# Style A: "Cell [04] | id: 3LpSesAhP8jm | type: code"
RE_CELL_A = re.compile(
    r"^\s*Cell\s*\[(?P<num>\d+)\]\s*\|\s*id:\s*(?P<cid>[^\s|]+)\s*\|\s*type:\s*(?P<ctype>\w+)",
    re.I,
)
# Table of Contents dot-leader lines like "Cell 01 · Probe the box . . . . . . 16"
RE_TOC_LEADER = re.compile(r"(?:\.\s*){4,}\d*\s*$")
RE_TOC_ONLY = re.compile(r"^(?:[\s.·•…0-9\-–—]+|Cell\s+\d+\b.*(?:\.\s*){3,}\d*)$", re.I)

# Style B: "Cell 00 • In [2] import subprocess..." or "Cell 00 · In [2] ..."
RE_CELL_B = re.compile(
    r"^\s*Cell\s+(?P<num>\d+)\s*[•·|\-–—]\s*(?:In\s*\[(?P<ec>\d+|\s*)\])?\s*(?P<title>.*)$",
    re.I,
)
# Style C: "In [12]:" or "In[12]:"
RE_CELL_C = re.compile(r"^\s*In\s*\[(?P<ec>\d+)\]\s*:\s*(?P<rest>.*)$")

# Style D: Source-file monograph listings ("Source File: siva/repo_graph_v2.py (1,001 lines, ...)" + "  1 | code")
RE_SRC_HEADING = re.compile(r"^\s*(?P<tag>[A-Z]{2,6}-\d+)\.\s+(?P<rest>.+)$")
RE_SRC_FILE = re.compile(r"^\s*Source\s+File\s*:\s*(?P<path>[^\s(]+)", re.I)
RE_PIPE_LINE = re.compile(r"^\s*\d{1,6}\s*\| ?(?P<code>.*)$")
RE_PIPE_CONT = re.compile(r"^\s*\| ?(?P<code>.*)$")
RE_PAIRED_OUT = re.compile(
    r"^\s*(?:Paired\b[^:]{0,80}(?:JSON|Output|Report)|Real-Execution\s+JSON\s+Report)\s*:\s*(?P<rest>.*)$",
    re.I,
)

# Output markers
RE_OUT_A = re.compile(r"^\s*(?:Output|Stdout|Execution\s+Output|Cell\s+Output)\s*:\s*(?P<rest>.*)$", re.I)
RE_OUT_B = re.compile(
    r"^\s*OUT\s*\[(?P<ec>\d*)\]\s*[—\-–•·:]?\s*(?:LIVE\s+EXECUTION\s+OUTPUT|EXECUTION\s+OUTPUT|OUTPUT)?\s*$",
    re.I,
)
RE_OUT_C = re.compile(r"^\s*Out\s*\[(?P<ec>\d+)\]\s*:\s*(?P<rest>.*)$")

# Page number lines (e.g. "Page 8", "Page 25 of 161", "— 14 —", "14 / 56")
RE_PAGE_NUM = re.compile(
    r"^\s*(?:Page\s+\d+(?:\s+of\s+\d+)?|\d+\s*/\s*\d+|[-–—]\s*\d+\s*[-–—]|\d{1,4})\s*$",
    re.I,
)

# Section headings that terminate an appendix / code transcript (only if clearly a major non-code heading)
RE_SECTION_END = re.compile(
    r"^\s*(?:Appendix\s+[B-Z]\b|PART\s+[IVX]+\b|References\s*$|Bibliography\s*$)",
    re.I,
)

# Code-like heuristic for fallback extraction on arbitrary PDFs
RE_CODE_LINE = re.compile(
    r"^\s*(?:"
    r"(?:from\s+[\w.]+\s+)?import\s+[\w.,\s*]+|"
    r"(?:async\s+)?def\s+\w+\s*\(|"
    r"class\s+\w+\s*[:(]|"
    r"@[\w.]+|"
    r"(?:if|elif|while|for|with|try|except|finally|return|yield|raise|assert|pass|break|continue)\b.*|"
    r"else\s*:|"
    r"[\w.\[\]]+\s*=\s*.+|"
    r"[\w.]+\([^)]*\)\s*|"
    r"#\s*.*|"
    r"[\}\]\)]+[,;:]?\s*$"
    r")"
)

LANG_BY_EXT = {
    ".py": "python", ".ipynb": "python", ".js": "javascript", ".mjs": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".jsx": "javascript",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cu": "cuda",
    ".rs": "rust", ".go": "go", ".java": "java", ".sh": "bash", ".bash": "bash",
    ".sql": "sql", ".json": "json", ".yaml": "yaml", ".yml": "yaml",
    ".html": "html", ".css": "css", ".md": "markdown",
}


# ---------------------------------------------------------------- PDF extraction


def _read_pdf_pages(path: Path) -> list[str]:
    """Return raw text per page using pypdf (with pymupdf fallback if available)."""
    try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(str(path))
        return [(p.extract_text() or "") for p in reader.pages]
    except Exception:
        pass
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
        return [page.get_text("text") or "" for page in doc]
    except Exception as e:
        raise RuntimeError(f"Could not read PDF (need pypdf or pymupdf): {e}") from e


def _strip_headers_footers(pages: list[str]) -> list[list[str]]:
    """Strip repeated running headers/footers and standalone page-number lines from each page."""
    if not pages:
        return []
    first_lines: Counter[str] = Counter()
    last_lines: Counter[str] = Counter()
    split_pages = [p.replace("\r\n", "\n").replace("\r", "\n").split("\n") for p in pages]

    for lines in split_pages:
        nonempty = [ln.strip() for ln in lines if ln.strip()]
        for ln in nonempty[:3]:
            if len(ln) <= 160:
                first_lines[ln] += 1
        for ln in nonempty[-2:]:
            if len(ln) <= 160:
                last_lines[ln] += 1

    thresh = max(3, int(len(pages) * 0.25))
    repeated = {ln for ln, c in first_lines.items() if c >= thresh} | {
        ln for ln, c in last_lines.items() if c >= thresh
    }

    cleaned: list[list[str]] = []
    for lines in split_pages:
        out = []
        n = len(lines)
        for idx, raw in enumerate(lines):
            s = raw.strip()
            # Only strip repeated running headers/footers near page edges (top 4 / bottom 3 lines)
            if (idx < 4 or idx >= n - 3) and (s in repeated or RE_PAGE_NUM.match(s)):
                continue
            out.append(raw.rstrip())
        cleaned.append(out)
    return cleaned


def _extract_doc_context(cleaned_pages: list[list[str]], max_chars: int = 3500) -> str:
    """Capture opening prose / title / abstract from the start of the PDF before code appendices."""
    buf: list[str] = []
    total = 0
    for lines in cleaned_pages[:6]:
        for ln in lines:
            if RE_CELL_A.match(ln) or RE_CELL_B.match(ln) or RE_CELL_C.match(ln):
                return "\n".join(buf)[:max_chars]
            s = ln.strip()
            if not s:
                continue
            buf.append(s)
            total += len(s) + 1
            if total >= max_chars:
                return "\n".join(buf)[:max_chars]
    return "\n".join(buf)[:max_chars]


def _guess_title(lines: list[str], fallback: str) -> str:
    """Pick a concise human-readable title for a cell from its first comment or signature."""
    for ln in lines[:12]:
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#"):
            t = re.sub(r"^#+\s*[=\-*•·]*\s*", "", s).strip(" =-*•·")
            if len(t) >= 4:
                return t[:96]
        if s.startswith(("def ", "async def ", "class ")):
            return s.split(":")[0][:96]
    for ln in lines[:6]:
        s = ln.strip()
        if s:
            return s[:84]
    return fallback


def _extract_structured_cells(cleaned_pages: list[list[str]]) -> list[dict]:
    """Extract explicit notebook cells (Style A, B, or C) + paired outputs across all pages."""
    # Flatten lines while preserving 1-based page numbers
    stream: list[tuple[int, str]] = []
    for pno, lines in enumerate(cleaned_pages, start=1):
        for ln in lines:
            stream.append((pno, ln))

    cells: list[dict] = []
    cur: dict | None = None
    in_output = False
    skip_next_stdout_tag = False

    def flush():
        nonlocal cur
        if not cur:
            return
        # Trim leading/trailing blank lines from code and output
        code = cur["code"]
        while code and not code[0].strip():
            code.pop(0)
        while code and not code[-1].strip():
            code.pop()
        out = cur["output"]
        while out and not out[0].strip():
            out.pop(0)
        while out and not out[-1].strip():
            out.pop()
        if code and not RE_TOC_ONLY.fullmatch(code[0].strip()) and any(ln.strip() and not RE_TOC_ONLY.fullmatch(ln.strip()) for ln in code):
            cells.append(cur)
        cur = None

    for pno, line in stream:
        m_a = RE_CELL_A.match(line)
        m_b = RE_CELL_B.match(line) if (not m_a and not RE_TOC_LEADER.search(line)) else None
        m_c = RE_CELL_C.match(line) if not (m_a or m_b) else None

        if m_a or m_b or m_c:
            flush()
            in_output = False
            skip_next_stdout_tag = False
            if m_a:
                if (m_a.group("ctype") or "code").lower() != "code":
                    continue
                num = m_a.group("num")
                cid = m_a.group("cid")
                cur = {
                    "label": f"Cell {num}",
                    "cell_id": cid,
                    "hint_title": "",
                    "language": "python",
                    "page_start": pno,
                    "page_end": pno,
                    "code": [],
                    "output": [],
                }
            elif m_b:
                num = m_b.group("num")
                ec = (m_b.group("ec") or "").strip()
                hint = (m_b.group("title") or "").strip()
                cur = {
                    "label": f"Cell {num}" + (f" [In {ec}]" if ec else ""),
                    "cell_id": f"in_{ec}" if ec else f"cell_{num}",
                    "hint_title": hint[:96],
                    "language": "python",
                    "page_start": pno,
                    "page_end": pno,
                    "code": [],
                    "output": [],
                }
            else:
                assert m_c is not None
                ec = m_c.group("ec")
                rest = m_c.group("rest") or ""
                cur = {
                    "label": f"In [{ec}]",
                    "cell_id": f"in_{ec}",
                    "hint_title": "",
                    "language": "python",
                    "page_start": pno,
                    "page_end": pno,
                    "code": [rest] if rest.strip() else [],
                    "output": [],
                }
            continue

        if cur is None:
            continue

        # Check if a major non-code appendix/section starts while we are in output
        if in_output and RE_SECTION_END.match(line):
            flush()
            in_output = False
            continue

        # Detect output section transition
        if not in_output:
            mo_a = RE_OUT_A.match(line)
            mo_b = RE_OUT_B.match(line) if not mo_a else None
            mo_c = RE_OUT_C.match(line) if not (mo_a or mo_b) else None
            if mo_a or mo_b or mo_c:
                in_output = True
                cur["page_end"] = pno
                if mo_a and mo_a.group("rest").strip():
                    cur["output"].append(mo_a.group("rest"))
                elif mo_c and mo_c.group("rest").strip():
                    cur["output"].append(mo_c.group("rest"))
                elif mo_b:
                    skip_next_stdout_tag = True
                continue
            cur["code"].append(line)
            cur["page_end"] = pno
        else:
            if skip_next_stdout_tag and line.strip().lower() in ("stdout", "stderr", "text/plain"):
                skip_next_stdout_tag = False
                continue
            skip_next_stdout_tag = False
            cur["output"].append(line)
            cur["page_end"] = pno

    flush()
    return cells


def _extract_source_file_cells(cleaned_pages: list[list[str]]) -> list[dict]:
    """Extract monograph source-file listings ('Source File: path' + pipe-numbered lines + paired JSON reports)."""
    stream: list[tuple[int, str]] = []
    for pno, lines in enumerate(cleaned_pages, start=1):
        for ln in lines:
            stream.append((pno, ln))

    cells: list[dict] = []
    cur: dict | None = None
    in_output = False
    pending_tag = ""
    pending_title = ""

    def flush() -> None:
        nonlocal cur
        if not cur:
            return
        code = cur["code"]
        while code and not code[0].strip():
            code.pop(0)
        while code and not code[-1].strip():
            code.pop()
        out = cur["output"]
        while out and not out[0].strip():
            out.pop(0)
        while out and not out[-1].strip():
            out.pop()
        if code:
            cells.append(cur)
        cur = None

    for pno, line in stream:
        m_hd = RE_SRC_HEADING.match(line)
        if m_hd:
            flush()
            in_output = False
            pending_tag = m_hd.group("tag").strip()
            pending_title = m_hd.group("rest").strip()
            continue

        m_sf = RE_SRC_FILE.match(line)
        if m_sf:
            flush()
            in_output = False
            fpath = m_sf.group("path").strip().rstrip(".,;:")
            ext = os.path.splitext(fpath)[1].lower()
            lang = LANG_BY_EXT.get(ext, "python")
            lbl = f"{pending_tag} · {fpath}" if pending_tag else fpath
            hint = f"{fpath} — {pending_title}" if pending_title else fpath
            cur = {
                "label": lbl[:80],
                "cell_id": (pending_tag.lower().replace("-", "_") if pending_tag else f"src_{len(cells)}"),
                "hint_title": hint[:120],
                "language": lang,
                "page_start": pno,
                "page_end": pno,
                "code": [],
                "output": [],
            }
            pending_tag = ""
            pending_title = ""
            continue

        if cur is None:
            # Handle wrapped second line of a heading right before "Source File:"
            if pending_title and line.strip() and not RE_PAIRED_OUT.match(line):
                pending_title = (pending_title + " " + line.strip())[:140]
            continue

        m_out = RE_PAIRED_OUT.match(line)
        if m_out:
            in_output = True
            cur["page_end"] = pno
            rest = (m_out.group("rest") or "").strip()
            if rest:
                cur["output"].append(f"=== {rest} ===")
            continue

        if not in_output:
            m_pl = RE_PIPE_LINE.match(line)
            if m_pl:
                cur["code"].append(m_pl.group("code"))
                cur["page_end"] = pno
                continue
            m_pc = RE_PIPE_CONT.match(line)
            if m_pc:
                if cur["code"]:
                    cur["code"][-1] = cur["code"][-1] + m_pc.group("code")
                else:
                    cur["code"].append(m_pc.group("code"))
                cur["page_end"] = pno
                continue
            # Ignore stray page headers/footers between pipe-numbered lines
            continue
        else:
            if RE_SECTION_END.match(line):
                flush()
                in_output = False
                continue
            cur["output"].append(line)
            cur["page_end"] = pno

    flush()
    return cells


def _extract_fenced_or_heuristic_cells(cleaned_pages: list[list[str]]) -> list[dict]:
    """Fallback for PDFs with Markdown code fences or embedded code listings."""
    stream: list[tuple[int, str]] = []
    for pno, lines in enumerate(cleaned_pages, start=1):
        for ln in lines:
            stream.append((pno, ln))

    # First try fenced code blocks ```...```
    cells: list[dict] = []
    in_fence = False
    lang = "python"
    buf: list[str] = []
    p_start = 1
    p_end = 1
    for pno, ln in stream:
        s = ln.strip()
        if s.startswith("```"):
            if not in_fence:
                in_fence = True
                lang = s[3:].strip().lower() or "python"
                buf = []
                p_start = pno
                p_end = pno
            else:
                in_fence = False
                if any(x.strip() for x in buf):
                    cells.append({
                        "label": f"Block {len(cells) + 1:02d}",
                        "cell_id": f"fence_{len(cells)}",
                        "hint_title": "",
                        "language": lang,
                        "page_start": p_start,
                        "page_end": p_end,
                        "code": buf,
                        "output": [],
                    })
            continue
        if in_fence:
            buf.append(ln)
            p_end = pno

    if cells:
        return cells

    # Second fallback: contiguous runs of code-like lines (>= 4 lines)
    run: list[tuple[int, str]] = []

    def commit_run():
        nonlocal run
        nonblank = [x for _, x in run if x.strip()]
        # Require at least 4 non-blank code lines and at least 2 strong code tokens
        strong = sum(
            1 for x in nonblank
            if re.search(r"\b(def |class |import |from |return |for |while |if |torch\.|np\.|self\.)|==|!=|\(\)", x)
        )
        if len(nonblank) >= 4 and strong >= 2:
            cells.append({
                "label": f"Listing {len(cells) + 1:02d}",
                "cell_id": f"list_{len(cells)}",
                "hint_title": "",
                "language": "python",
                "page_start": run[0][0],
                "page_end": run[-1][0],
                "code": [x for _, x in run],
                "output": [],
            })
        run = []

    for pno, ln in stream:
        s = ln.strip()
        is_code = bool(s) and bool(RE_CODE_LINE.match(ln)) and len(s) < 160
        if is_code or (run and not s):
            run.append((pno, ln))
        else:
            commit_run()
    commit_run()
    return cells


def _finalize_cells(raw_cells: list[dict]) -> tuple[list[dict], dict]:
    """Attach stable global line numbers, cell indices, and summary stats."""
    out_cells: list[dict] = []
    gline = 1
    code_lines = 0
    with_out = 0
    md_cells = 0

    for idx, rc in enumerate(raw_cells):
        ctype = rc.get("cell_type") or "code"
        if ctype == "markdown":
            md_cells += 1
            md_text = str(rc.get("markdown") or "").strip()
            out_cells.append({
                "index": idx,
                "cell_type": "markdown",
                "label": rc.get("label") or f"Markdown {idx:02d}",
                "cell_id": rc.get("cell_id") or f"md_{idx}",
                "title": rc.get("hint_title") or rc.get("label") or f"Markdown {idx}",
                "language": "markdown",
                "page_start": int(rc.get("page_start") or 1),
                "page_end": int(rc.get("page_end") or 1),
                "start_line": gline,
                "end_line": gline - 1,
                "lines": [],
                "markdown": md_text,
                "output": "",
                "output_lines": 0,
                "rich_outputs": [],
                "explain": False,
            })
            continue

        raw_lines = rc["code"]
        lines_obj = []
        start_g = gline
        for cl_idx, txt in enumerate(raw_lines, start=1):
            lines_obj.append({"n": gline, "cell_line": cl_idx, "text": txt})
            if txt.strip():
                code_lines += 1
            gline += 1
        end_g = gline - 1
        output_text = "\n".join(rc.get("output") or []).strip()
        rich_outputs = rc.get("rich_outputs") or []
        if output_text or rich_outputs:
            with_out += 1
        hint_title = (rc.get("hint_title") or "").strip()
        title = _guess_title(raw_lines, hint_title or rc.get("label") or f"Cell {idx}")
        if hint_title and (not title or title.startswith(("import ", "from ", "# " + hint_title))):
            title = hint_title
        cell_obj = {
            "index": idx,
            "cell_type": "code",
            "label": rc.get("label") or f"Cell {idx:02d}",
            "cell_id": rc.get("cell_id") or f"c{idx}",
            "title": title,
            "language": rc.get("language") or "python",
            "page_start": int(rc.get("page_start") or 1),
            "page_end": int(rc.get("page_end") or 1),
            "start_line": start_g,
            "end_line": end_g,
            "lines": lines_obj,
            "output": output_text,
            "output_lines": len(output_text.splitlines()) if output_text else len(rich_outputs),
        }
        if rc.get("execution_count") is not None:
            cell_obj["execution_count"] = rc.get("execution_count")
        if rich_outputs:
            cell_obj["rich_outputs"] = rich_outputs
        out_cells.append(cell_obj)

    stats = {
        "cells": len(out_cells),
        "code_cells": len(out_cells) - md_cells,
        "markdown_cells": md_cells,
        "total_lines": gline - 1,
        "code_lines": code_lines,
        "cells_with_output": with_out,
    }
    return out_cells, stats


# ---------------------------------------------------------------- Notebook / Source extraction


def _extract_ipynb(path: Path) -> dict:
    nb = json.loads(path.read_text("utf-8", errors="replace"))
    raw_cells: list[dict] = []
    last_md = ""
    doc_ctx_parts: list[str] = []
    code_seq = 0
    nb_lang = (
        ((nb.get("metadata") or {}).get("language_info") or {}).get("name")
        or ((nb.get("metadata") or {}).get("kernelspec") or {}).get("language")
        or "python"
    )
    if not isinstance(nb_lang, str) or not nb_lang.strip():
        nb_lang = "python"
    nb_lang = nb_lang.strip().lower()

    for idx, c in enumerate(nb.get("cells") or []):
        ctype = c.get("cell_type")
        src = c.get("source") or []
        text = "".join(src) if isinstance(src, list) else str(src)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if ctype == "markdown":
            md_clean = text.strip()
            if not md_clean:
                continue
            md_title = ""
            for ln in md_clean.splitlines():
                s = ln.strip().lstrip("#").strip()
                if s:
                    md_title = s[:96]
                    last_md = md_title
                    break
            if len(doc_ctx_parts) < 5:
                doc_ctx_parts.append(md_clean[:800])
            raw_cells.append({
                "cell_type": "markdown",
                "label": f"Markdown {idx:02d}",
                "cell_id": str(c.get("id") or f"nb_md_{idx}"),
                "hint_title": md_title or f"Section {idx}",
                "language": "markdown",
                "page_start": len(raw_cells) + 1,
                "page_end": len(raw_cells) + 1,
                "code": [],
                "markdown": md_clean,
                "output": [],
                "rich_outputs": [],
            })
            continue
        if ctype != "code":
            continue
        code_lines = text.splitlines()
        if not any(x.strip() for x in code_lines):
            continue
        outs: list[str] = []
        rich_outs: list[dict] = []
        for o in c.get("outputs") or []:
            otype = o.get("output_type")
            if otype == "stream":
                t = o.get("text") or ""
                s = "".join(t) if isinstance(t, list) else str(t)
                outs.append(s)
                if s:
                    rich_outs.append({"type": "stream", "name": str(o.get("name") or "stdout"), "text": s[:40000]})
            elif otype in ("execute_result", "display_data"):
                data = o.get("data") or {}
                added_rich = False
                for img_mime in ("image/png", "image/jpeg", "image/svg+xml"):
                    if img_mime in data:
                        raw_img = data[img_mime]
                        img_str = "".join(raw_img) if isinstance(raw_img, list) else str(raw_img)
                        img_str = img_str.strip()
                        if img_str and len(img_str) <= 1_800_000:
                            rich_outs.append({"type": "image", "mime": img_mime, "data": img_str})
                            added_rich = True
                            break
                if "text/markdown" in data:
                    t = data["text/markdown"]
                    s = "".join(t) if isinstance(t, list) else str(t)
                    outs.append(s)
                    if s.strip() and not added_rich:
                        rich_outs.append({"type": "markdown", "text": s[:30000]})
                        added_rich = True
                if "text/html" in data and not added_rich:
                    t = data["text/html"]
                    s = "".join(t) if isinstance(t, list) else str(t)
                    if s.strip() and len(s) <= 80000:
                        rich_outs.append({"type": "html", "text": s})
                        added_rich = True
                if "text/plain" in data:
                    t = data["text/plain"]
                    s = "".join(t) if isinstance(t, list) else str(t)
                    outs.append(s)
                    if not added_rich and s.strip():
                        rich_outs.append({"type": "text", "text": s[:40000]})
                        added_rich = True
                elif added_rich and not outs:
                    outs.append("[Rich figure / image output]")
            elif otype == "error":
                tb = o.get("traceback") or []
                clean_tb = [re.sub(r"\x1b\[[0-9;]*m", "", str(x)) for x in tb]
                err_txt = "\n".join(clean_tb) or f"{o.get('ename')}: {o.get('evalue')}"
                outs.append(err_txt)
                rich_outs.append({
                    "type": "error",
                    "ename": str(o.get("ename") or "Error"),
                    "evalue": str(o.get("evalue") or ""),
                    "text": err_txt[:30000],
                })
        ec = c.get("execution_count")
        raw_cells.append({
            "cell_type": "code",
            "execution_count": ec,
            "label": f"Cell {code_seq:02d}" + (f" [In {ec}]" if ec is not None else ""),
            "cell_id": str(c.get("id") or f"nb_{idx}"),
            "hint_title": last_md,
            "language": nb_lang,
            "page_start": code_seq + 1,
            "page_end": code_seq + 1,
            "code": code_lines,
            "output": "\n".join(outs).splitlines(),
            "rich_outputs": rich_outs,
        })
        code_seq += 1
        last_md = ""

    cells, stats = _finalize_cells(raw_cells)
    return {
        "title": path.name,
        "source_type": "ipynb",
        "pages": max(1, code_seq),
        "doc_context": "\n\n".join(doc_ctx_parts)[:3500],
        "stats": stats,
        "cells": cells,
    }


def _extract_source(path: Path) -> dict:
    text = path.read_text("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    ext = path.suffix.lower()
    lang = LANG_BY_EXT.get(ext, "python")

    # Split by `# %%` cell markers if present, else keep logical chunks (~120 lines max per cell)
    if re.search(r"^#\s*%%", text, re.M):
        parts = re.split(r"(?=^#\s*%%)", text, flags=re.M)
        raw_cells = []
        for idx, part in enumerate(parts):
            lines = part.splitlines()
            if not any(x.strip() for x in lines):
                continue
            raw_cells.append({
                "label": f"Section {idx + 1:02d}",
                "cell_id": f"sec_{idx}",
                "hint_title": "",
                "language": lang,
                "page_start": 1,
                "page_end": 1,
                "code": lines,
                "output": [],
            })
    else:
        all_lines = text.splitlines()
        raw_cells = [{
            "label": path.name,
            "cell_id": "file_0",
            "hint_title": path.name,
            "language": lang,
            "page_start": 1,
            "page_end": 1,
            "code": all_lines,
            "output": [],
        }]

    cells, stats = _finalize_cells(raw_cells)
    return {
        "title": path.name,
        "source_type": ext.lstrip(".") or "code",
        "pages": 1,
        "doc_context": f"Source file {path.name} ({lang}, {stats['total_lines']} lines).",
        "stats": stats,
        "cells": cells,
    }


def extract_file(path: str | Path, title: str | None = None) -> dict:
    """Extract structured code cells & outputs from a PDF, .ipynb, or source code file."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"File not found: {p}")
    ext = p.suffix.lower()
    if ext == ".ipynb":
        doc = _extract_ipynb(p)
    elif ext == ".pdf":
        pages = _read_pdf_pages(p)
        cleaned = _strip_headers_footers(pages)
        doc_ctx = _extract_doc_context(cleaned)
        raw_cells = _extract_structured_cells(cleaned)
        if not raw_cells:
            raw_cells = _extract_source_file_cells(cleaned)
        if not raw_cells:
            raw_cells = _extract_fenced_or_heuristic_cells(cleaned)
        cells, stats = _finalize_cells(raw_cells)
        doc = {
            "title": title or p.name,
            "source_type": "pdf",
            "pages": len(pages),
            "doc_context": doc_ctx,
            "stats": stats,
            "cells": cells,
        }
    else:
        doc = _extract_source(p)
    if title:
        doc["title"] = title
    return doc


def extract_text(code: str, title: str = "Pasted code", language: str = "python") -> dict:
    """Extract cells from pasted raw code or markdown text."""
    text = (code or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_cells = _extract_structured_cells([text.splitlines()])
    if not raw_cells:
        raw_cells = [{
            "label": "Cell 00",
            "cell_id": "paste_0",
            "hint_title": title,
            "language": language or "python",
            "page_start": 1,
            "page_end": 1,
            "code": text.splitlines(),
            "output": [],
        }]
    cells, stats = _finalize_cells(raw_cells)
    return {
        "title": title,
        "source_type": "paste",
        "pages": 1,
        "doc_context": f"Pasted {language} code ({stats['total_lines']} lines).",
        "stats": stats,
        "cells": cells,
    }
