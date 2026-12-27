"""Code Codex: 2-agent multi-pass hierarchical code explainer & dynamic bracketing engine.

Given a PDF (monograph / notebook transcript / report), .ipynb notebook, or source file:
  1. Extracts every code cell, line of code (LOC), and paired execution output (`codex_extract.py`).
  2. Launches two specialist agents concurrently:
     - Agent 1 (Vyakhya · Line Explainer): walks through the entire codebase with global context and
       writes a crisp, tappable line-by-line explanation (`short`, `detail`, `role`) for every LOC.
     - Agent 2 (Rachana · Block & Multi-Block Architect): runs a true multi-pass analysis:
         * Pass 1 (Forward Pass): sweeps cell-by-cell carrying running state, dynamically bracketing
           contiguous code lines into functional Blocks (with optional nested sub-blocks), linking
           each bracket to its core purpose, inputs/outputs, and execution output evidence.
         * Pass 2 (Global Relational & Multi-Block Pass): reads ALL Pass-1 blocks across the entire
           codebase together, discovers cross-bracket relationships (feeds, patches, invokes,
           evaluates, configures, validates, reuses), and composes nested Multi-Blocks (subsystems /
           stages) + an overall architecture summary.
         * Pass 3 (Cross-Link Refinement Pass): revisits each Multi-Block's brackets with full
           global hindsight to attach refined `codebase_role` notes and bidirectional relation links.
  3. Persists incremental checkpoints to `<data>/codex/<id>/artifact.json` and builds a portable
     self-contained interactive HTML artifact `<data>/codex/<id>/artifact.html`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from aiohttp import web

from .codex_extract import extract_file, extract_text
from .bundle import MIME_SABHA, build_codex_bundle, safe_bundle_filename
from .codex_export import render_html
from .codex_links import code_relations, extract_outline, file_links, merge as merge_relations
from .codex_repo import RepoCache
from .talk import ChatError, stream_chat, strip_think
from .util import ApiError, new_id, now

log = logging.getLogger("sabha.codex")

HUES = ("sky", "mint", "lilac", "sun", "rose", "coral")
ROLES = ("setup", "io", "data", "model", "patch", "compute", "control", "metric", "eval", "output", "comment")
REL_KINDS = ("feeds", "patches", "configures", "defines", "invokes", "evaluates", "validates", "reuses", "contrasts")
NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.15}
LINE_CHUNK = 16          # tuned for vLLM --max-num-seqs 8 continuous batching: zero truncation retries, 16+ parallel waves across 2 GPUs
BLOCK_CHUNK = 140        # parallel Pass-1 windows snapped to function/class boundaries
SLOTS_PER_MODEL = 8      # matches vLLM --max-num-seqs 8 so overflow balances cleanly across GPUs
BG_SLOTS_NORMAL = 6      # keep 2 vLLM slots hot & open so interactive user doubts enter immediately (0 queue wait)
BG_SLOTS_YIELD = 2       # while user is actively asking a doubt, throttle new bg dispatches without stopping bg jobs
SEATS = ("auto", "deep", "reader")
BIG_PASS2_BLOCKS = 80    # above this, Pass 2 groups files/packages into systems first, then relates blocks per system
MEGA_LINES = 25_000      # above this (up to 1.5M LOC), auto-tiers: deep LLM on core hubs + static AST + package LLM
MEGA_FILES = 80
MEGA_CORE_FILES = 40     # top architectural hub files getting full deep LLM Pass-1 in mega-scale mode
SAVE_INTERVAL_S = 4.0    # debounce disk flushes during high-concurrency streaming so event loop never stalls
EMIT_INTERVAL_S = 0.35
MAX_UPLOAD_BYTES = 64 * 2**20

# ---------------------------------------------------------------- Prompts

LINE_SYSTEM = (
    "You are Agent 1 (Vyakhya), a senior systems & ML code explainer in Sabha. "
    "Your job is to explain EVERY non-blank line of code accurately, crisply, and in context of the "
    "whole codebase and its execution output. Never skip lines. Output STRICT JSON only — no markdown "
    "preamble, no trailing commentary."
)

LINE_PROMPT = """CODEBASE OVERVIEW:
{doc_map}

CURRENT CELL: {cell_label} — {cell_title} (lines L{cell_start}..L{cell_end}, language: {lang})
EXECUTION OUTPUT SNIPPET:
{output_snippet}

CONTEXT BEFORE:
{ctx_before}

TARGET LINES (explain EVERY numbered line below):
{target_lines}

CONTEXT AFTER:
{ctx_after}

For EVERY numbered line in TARGET LINES, return a compact 4-element array:
[line_number_int, "3-6 word gloss", "1 crisp technical sentence: exact mechanics, WHY here (types/shapes/flags), and link to surrounding vars", "role"]
Allowed roles: setup | io | data | model | patch | compute | control | metric | eval | output | comment

Return ONLY valid JSON:
{{"lines": [[{example_n}, "short gloss", "crisp 1-sentence technical explanation", "setup"]]}}"""


PASS1_SYSTEM = (
    "You are Agent 2 (Rachana), a senior software & ML architect in Sabha doing PASS 1 "
    "of a multi-pass hierarchical code analysis. You dynamically bracket contiguous code lines that "
    "serve a cohesive functional / core purpose — NOT blindly splitting by syntax, but grouping lines "
    "that act together as one meaningful functional unit (and optionally nesting sub-blocks inside "
    "large complex blocks). Output STRICT JSON only."
)

PASS1_PROMPT = """CODEBASE OVERVIEW:
{doc_map}

FILE / CELL OUTLINE ({cell_label} — {cell_title}, L{cell_start}..L{cell_end}):
{file_outline}

CELL EXECUTION OUTPUT SNIPPET:
{output_snippet}

WINDOW TO BRACKET (lines L{seg_start}..L{seg_end}):
{numbered_code}

Task (Pass 1 — Dynamic Functional Bracketing):
Partition lines L{seg_start}..L{seg_end} into cohesive, non-overlapping functional BRACKETS (blocks).
- Every non-trivial contiguous group of lines with a clear functional purpose belongs to a bracket.
- Short window (<=20 lines): 1-3 brackets; longer window (~100-140 lines): 3-7 brackets.
- If a bracket spans >=24 lines with distinct inner phases, include 2-3 nested "sub_blocks" inside [start_line, end_line].
- Ground "output_evidence" in execution output when relevant (or "").
- Pick semantic "hue" from: sky, mint, lilac, sun, rose, coral.

Return ONLY valid JSON:
{{
  "blocks": [
    {{
      "start_line": {seg_start},
      "end_line": {seg_end},
      "title": "3-7 word functional name",
      "core_purpose": "1-2 crisp sentences on the core functional purpose",
      "how": "1-2 sentences on concrete mechanism / algorithm / key settings",
      "inputs": ["upstream var, file, model, or config"],
      "outputs": ["produced artifact, var, patch, or metric"],
      "output_evidence": "exact metric/behavior seen in output, or empty string",
      "hue": "sky",
      "sub_blocks": []
    }}
  ],
  "state_update": "1 concise sentence on what this window establishes"
}}"""

PACKAGE_SYSTEM = (
    "You are Agent 2 (Rachana), a principal software architect summarizing a package of structurally "
    "bracketed files in a large repository. For each block id, write a crisp functional title, "
    "core_purpose (1-2 sentences), and how (1 sentence). Output STRICT JSON only."
)

PACKAGE_PROMPT = """REPOSITORY: {title}
PACKAGE / DIRECTORY: {pkg}

FILES & STRUCTURAL BLOCKS:
{pkg_digest}

Return ONLY valid JSON mapping block IDs to crisp architectural summaries:
{{"blocks": {{"B01": {{"title": "3-6 word name", "core_purpose": "1-2 sentences", "how": "1 sentence", "hue": "sky"}}}}}}"""


PASS2_SYSTEM = (
    "You are Agent 2 (Rachana) doing PASS 2 (Global Relational & Multi-Block Synthesis). "
    "You have already completed Pass 1 over the entire codebase. Now you see EVERY functional block "
    "across ALL cells simultaneously. Your job is to:\n"
    "1) Compose a nested hierarchical Multi-Block architecture that groups Pass-1 blocks into higher-level "
    "subsystems / pipeline stages (every Pass-1 block must belong to exactly one Multi-Block).\n"
    "2) Discover meaningful cross-block relationships across the codebase (how earlier brackets feed, "
    "patch, configure, define, invoke, evaluate, validate, reuse, or contrast with later brackets).\n"
    "3) Write a sharp global architecture summary grounded in the real code and execution outputs.\n"
    "Output STRICT JSON only."
)

PASS2_PROMPT = """DOCUMENT CONTEXT:
{doc_context}

COMPLETE PASS-1 BLOCK INVENTORY ACROSS THE ENTIRE CODEBASE ({n_blocks} blocks across {n_cells} cells):
{block_inventory}

LINKS FOUND IN THE CODE ITSELF (calls and shared names; these are certain, build on them):
{code_links}

Task (Pass 2 — Multi-Block Hierarchy & Cross-Bracket Relations):
1. Group ALL {n_blocks} block IDs ({all_block_ids}) into 2 to {max_mb} coherent Multi-Blocks (MB01, MB02, ...).
   - Every Pass-1 block ID MUST appear in exactly ONE Multi-Block's "block_ids" array (no block left out).
   - Keep each Multi-Block's "core_purpose" and "architecture_role" to 1 crisp sentence.
2. Static code links above are ALREADY attached automatically. In "relations", add ONLY up to {target_rels} high-level conceptual edges not already obvious from code links.
   - Allowed "kind": feeds | patches | configures | defines | invokes | evaluates | validates | reuses | contrasts
3. List 1-2 key inter-Multi-Block edges in each Multi-Block's "relations" array.
4. {roles_rule}

Return ONLY valid JSON:
{{
  "architecture": {{
    "headline": "One crisp sentence capturing the entire codebase",
    "summary": "2-3 dense sentences explaining the end-to-end architecture and core design patterns.",
    "layers": [
      {{"id": "L1", "title": "High-level phase name", "multiblock_ids": ["MB01"]}}
    ]
  }},
  "multiblocks": [
    {{
      "id": "MB01",
      "title": "Subsystem / Stage name",
      "core_purpose": "1 crisp sentence on this Multi-Block's purpose",
      "architecture_role": "1 crisp sentence on how it drives/supports the codebase",
      "block_ids": ["B01", "B02"],
      "key_outcomes": "Brief key result/artifact or empty string",
      "hue": "sky",
      "relations": [{{"target": "MB02", "kind": "feeds", "why": "passes loaded model & tokenizer"}}]
    }}
  ],
  "relations": [
    {{"from": "B01", "to": "B04", "kind": "configures", "why": "sets directories and env used by the script writer"}}
  ],
  "block_roles": {{}}
}}"""


PASS3_SYSTEM = (
    "You are Agent 2 (Rachana) doing PASS 3 (Refinement & Cross-Link Enrichment). "
    "Given a Multi-Block, its child blocks, and the rest of the codebase architecture, refine each "
    "child block's global `codebase_role` and catch any missed subtle cross-bracket relationships. "
    "Output STRICT JSON only."
)

PASS3_PROMPT = """GLOBAL ARCHITECTURE:
{arch_summary}

ALL MULTIBLOCKS:
{mb_list}

FOCUS MULTIBLOCK: {mb_id} — {mb_title}
Purpose: {mb_purpose}
Child Blocks:
{child_blocks}

Existing relations touching this Multi-Block:
{existing_rels}

Refine each child block's `codebase_role` (1 crisp sentence on how this bracket relates to sibling brackets and other Multi-Blocks), and optionally add up to 2 newly noticed cross-bracket `extra_relations` (only between valid block IDs: {valid_ids}).

Return ONLY valid JSON:
{{
  "block_roles": {{"B01": "..."}},
  "extra_relations": []
}}"""


SYSTEMS_SYSTEM = (
    "You are Agent 2 (Rachana) doing PASS 2 on a large repository. You see every picked file with the titles of "
    "its Pass-1 blocks. Group the files into the systems a senior developer would name when explaining the "
    "repository to a newcomer. Output STRICT JSON only."
)

SYSTEMS_PROMPT = """DOCUMENT CONTEXT:
{doc_context}

FILES AND THEIR BLOCKS ({n_files} files, {n_blocks} blocks):
{file_digest}

FILE IMPORTS FOUND IN THE CODE:
{file_imports}

Task: group the files into 3 to {max_mb} systems (for example "GPU runtime and model serving", "Web UI", "Agent
loop", "Storage"). Name each system by what it does, in plain words.
- Every file belongs to exactly one system (list it under "files").
- Only if one file clearly serves two systems, list the block ids that belong elsewhere under that other system's
  "block_ids".

Return ONLY valid JSON:
{{
  "architecture": {{
    "headline": "One crisp sentence capturing the whole repository",
    "summary": "3-5 sentences: what the repository does end to end and how its systems work together.",
    "layers": [{{"id": "L1", "title": "High-level phase name", "multiblock_ids": ["MB01"]}}]
  }},
  "multiblocks": [
    {{"title": "System name", "core_purpose": "2 sentences", "architecture_role": "how it drives or supports the rest",
      "key_outcomes": "what it produces", "hue": "sky", "files": ["path/a.py"], "block_ids": []}}
  ]
}}"""

SYSRELS_SYSTEM = (
    "You are Agent 2 (Rachana) relating the blocks of one system to the rest of a repository. Use the code links "
    "you are given as facts. Output STRICT JSON only."
)

SYSRELS_PROMPT = """SYSTEM {mb_id}: {mb_title}
Purpose: {mb_purpose}

ITS BLOCKS:
{own_blocks}

BLOCKS ELSEWHERE THAT IT TOUCHES:
{other_blocks}

LINKS FOUND IN THE CODE (certain):
{code_links}

Task: list up to {n_rels} relations that start or end at this system's blocks, the ones a newcomer most needs to
understand how data and control move. Allowed "kind": feeds | patches | configures | defines | invokes | evaluates |
validates | reuses | contrasts. Also give each of this system's blocks a one-sentence "block_roles" entry.

Return ONLY valid JSON:
{{"relations": [{{"from": "B01", "to": "B08", "kind": "feeds", "why": "..."}}], "block_roles": {{"B01": "..."}}}}"""

FIND_SYSTEM = (
    "You help a developer find code. Given a question and a list of code blocks, pick the blocks that answer it. "
    "Never invent a block id. Output STRICT JSON only."
)

FIND_PROMPT = """REPOSITORY: {title}
QUESTION: {question}

CANDIDATE BLOCKS (id · where · title — purpose · words in its code):
{candidates}

Pick the 1 to 6 blocks that best answer the question, best first. If none fits, return an empty list and say so.
Return ONLY valid JSON:
{{"answer": "1-2 plain sentences that answer the question and name the main place", "hits": [{{"id": "B12", "why": "one short sentence"}}]}}"""

FIND_SYNONYMS = {
    "gpu": "gpu cuda device nvidia vram torch.cuda cuda() to(device) nvml nvidia-smi gpus accelerator",
    "cuda": "cuda gpu device kernel nvidia",
    "ui": "ui html css dom render view button page component frontend window element style layout",
    "frontend": "frontend ui html css dom render view component",
    "web": "web http html server route request fetch url",
    "server": "server http route handler listen port request response aiohttp flask fastapi express",
    "api": "api route endpoint handler request response http",
    "database": "database db sql sqlite query table postgres redis store",
    "db": "db database sql sqlite query table store",
    "auth": "auth token login password session key secret credential",
    "network": "network http fetch request socket url download upload",
    "train": "train training loss optimizer backward step epoch gradient lr",
    "training": "training train loss optimizer backward epoch",
    "model": "model layer forward weights network attention transformer",
    "data": "data dataset loader batch tokenizer load read csv",
    "config": "config settings options args argparse env flags default",
    "test": "test assert pytest expect mock",
    "log": "log logging logger print metrics wandb",
    "file": "file path open read write disk save load",
    "thread": "thread async await asyncio concurrency lock queue worker",
    "memory": "memory cache buffer allocate free oom vram",
    "error": "error exception raise try except catch fail retry",
}
FIND_STOP = set("which what where who how does do is are the a an of to in for on and or that this it its my our "
                "part parts code file files thing things control controls handle handles manage manages show "
                "me find there here about".split())


# ---------------------------------------------------------------- JSON helpers


def _parse_json_obj(raw: str) -> dict | None:
    """Robustly parse a JSON object from an LLM response (handles fences, chatter, trailing commas)."""
    s = strip_think(raw or "").strip()
    if not s:
        return None
    # Strip ```json ... ``` fences if present
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S | re.I)
    if m:
        s = m.group(1)
    else:
        i = s.find("{")
        j = s.rfind("}")
        if i != -1 and j > i:
            s = s[i : j + 1]
    no_commas = re.sub(r",(\s*[}\]])", r"\1", s)
    # models write \' (not a JSON escape) and stray backslashes from code ("\d"); keep the text, drop the error
    escapes = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", no_commas.replace("\\'", "'"))
    for candidate in (s, no_commas, escapes, _close_truncated(escapes)):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate, strict=False)   # strict=False: raw newlines inside strings are fine
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def _close_truncated(s: str) -> str:
    """An answer cut off by the token limit: keep everything up to the last complete item and close the brackets.
    Returns '' when there is nothing to save."""
    stack: list[str] = []
    in_str = esc = False
    best = ""
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack:
                return best
            stack.pop()
            if stack:   # a complete item inside a list or object: everything so far can be closed
                best = s[: i + 1] + "".join(reversed(stack))
            else:
                return s[: i + 1]
    return best


_TRIVIAL_DELIMS = re.compile(r"^[\}\]\)\s,;]+$")
_DECOR_COMMENT = re.compile(r"^(?:#|//|/\*|\*)\s*[-=_*~#]{3,}\s*(?:\*/)?$")


def _fast_trivial_line(text: str) -> tuple[str, str, str] | None:
    """Instant exact gloss for pure syntax delimiters & bare flow keywords so GPUs spend 100% of tokens on real logic."""
    s = text.strip()
    if not s:
        return None
    if _TRIVIAL_DELIMS.match(s):
        return f"Close block ({s[:12]})", f"Closes the enclosing lexical block, collection literal, or call argument list (`{s}`).", "control"
    if _DECOR_COMMENT.match(s):
        return "Visual section divider", "Decorative comment divider separating logical sections in this file.", "comment"
    low = s.rstrip(";").strip()
    simple = {
        "else:": ("Fallback branch", "Starts the `else` branch executed when the preceding condition is false.", "control"),
        "else {": ("Fallback branch", "Opens the `else` branch executed when the preceding condition is false.", "control"),
        "} else {": ("Fallback branch", "Closes the preceding branch and opens the `else` fallback block.", "control"),
        "try:": ("Start exception guard", "Begins a `try` block to catch and handle runtime exceptions cleanly.", "control"),
        "try {": ("Start exception guard", "Begins a `try` block to catch and handle runtime exceptions cleanly.", "control"),
        "finally:": ("Cleanup block", "Starts the `finally` block that runs unconditionally for cleanup.", "control"),
        "pass": ("No-op placeholder", "Explicit Python no-op placeholder satisfying block syntax.", "control"),
        "break": ("Exit enclosing loop", "Terminates the innermost loop immediately.", "control"),
        "continue": ("Skip to next iteration", "Skips the remainder of this loop body and advances to the next iteration.", "control"),
        "return": ("Return early (None)", "Exits the current function immediately without a return value.", "control"),
        "return None": ("Return None", "Exits the current function returning `None`.", "control"),
        "end": ("End block", "Closes the enclosing control or definition block.", "control"),
    }
    if low in simple:
        return simple[low]
    return None


def _split_windows(lines: list[dict], lang: str, target: int = BLOCK_CHUNK) -> list[list[dict]]:
    """Split a file/cell into Pass-1 windows snapped to top-level def/class boundaries when possible."""
    n = len(lines)
    if n <= target + 25:
        return [lines] if lines else []
    outline_ns = {ln_n for ln_n, _, _ in extract_outline(lines, lang, max_items=400)}
    windows: list[list[dict]] = []
    i = 0
    while i < n:
        end = min(n, i + target)
        if end < n:
            best = end
            for delta in range(0, 28):
                for cand in (end - delta, end + delta):
                    if i + 40 <= cand < n and lines[cand]["n"] in outline_ns:
                        best = cand
                        break
                if best != end:
                    break
            end = best
        windows.append(lines[i:end])
        i = end
    return windows


def _cell_outline_text(cell: dict, max_lines: int = 36) -> str:
    items = extract_outline(cell["lines"], cell.get("language") or "", max_items=max_lines)
    if not items:
        return f"(single block {cell['label']}, L{cell['start_line']}..L{cell['end_line']})"
    return "\n".join(f"L{n}: {hdr}" for n, _, hdr in items)


def _structural_blocks_for_cell(cell: dict) -> list[dict]:
    """Instant deterministic AST/symbol-accurate functional brackets for mega-scale repos (1M+ LOC)."""
    lines = cell["lines"]
    if not lines:
        return []
    c_start, c_end = cell["start_line"], cell["end_line"]
    lang = cell.get("language") or ""
    outline = extract_outline(lines, lang, max_items=250)
    if not outline:
        return [{
            "cell_index": cell["index"], "cell_label": cell["label"],
            "start_line": c_start, "end_line": c_end,
            "title": (cell.get("title") or cell["label"])[:90],
            "core_purpose": f"Implements module logic in `{cell['label']}` ({len(lines)} lines).",
            "how": f"Contains {lang or 'source'} definitions and statements across L{c_start}–L{c_end}.",
            "inputs": [], "outputs": [], "output_evidence": "",
            "hue": HUES[cell["index"] % len(HUES)], "sub_blocks": [],
            "multiblock_id": "", "codebase_role": "", "upstream": [], "downstream": [],
            "_structural": True,
        }]
    # Group nearby declarations into cohesive blocks (~40-260 lines each) so a 1M-LOC repo produces clean scannable blocks
    raw_spans: list[tuple[int, int, list[str]]] = []
    if outline[0][0] > c_start + 3:
        raw_spans.append((c_start, outline[0][0] - 1, ["Imports & setup"]))
    for idx, (ln_n, sym, _hdr) in enumerate(outline):
        nxt_n = outline[idx + 1][0] - 1 if idx + 1 < len(outline) else c_end
        if raw_spans and (nxt_n - raw_spans[-1][0] <= 120) and len(raw_spans[-1][2]) < 5 and raw_spans[-1][2] != ["Imports & setup"]:
            raw_spans[-1] = (raw_spans[-1][0], nxt_n, raw_spans[-1][2] + [sym])
        else:
            raw_spans.append((ln_n, max(ln_n, nxt_n), [sym]))
    out: list[dict] = []
    for idx, (sl, el, syms) in enumerate(raw_spans):
        lead = syms[0]
        title = lead if len(syms) == 1 else f"{lead} + {len(syms) - 1} more ({', '.join(syms[1:3])})"
        out.append({
            "cell_index": cell["index"], "cell_label": cell["label"],
            "start_line": sl, "end_line": el,
            "title": title[:96],
            "core_purpose": f"Defines {', '.join(syms[:5])} in `{cell['label']}`.",
            "how": f"Spans {el - sl + 1} lines of {lang or 'source'} code implementing {', '.join(syms[:4])}.",
            "inputs": [], "outputs": syms[:6], "output_evidence": "",
            "hue": HUES[(cell["index"] + idx) % len(HUES)], "sub_blocks": [],
            "multiblock_id": "", "codebase_role": "", "upstream": [], "downstream": [],
            "_structural": True,
        })
    return out


def _heuristic_line_explain(text: str) -> tuple[str, str, str]:
    """Deterministic fallback explanation if a model omits a line in a chunk."""
    s = text.strip()
    if not s:
        return "", "", "comment"
    if s.startswith("#"):
        body = s.lstrip("#").strip() or "Section comment"
        return f"Comment: {body[:55]}", f"Inline comment annotating the following code: {body}.", "comment"
    if s.startswith(("import ", "from ")):
        return f"Import {s[:52]}", f"Loads external or standard-library symbols via `{s}` for use in this cell.", "setup"
    if s.startswith(("def ", "async def ")):
        sig = s.split(":")[0]
        return f"Define {sig[:52]}", f"Declares callable `{sig}` encapsulating reusable logic in this cell.", "control"
    if s.startswith("class "):
        sig = s.split(":")[0]
        return f"Define {sig[:52]}", f"Declares class `{sig}` structuring state and behavior.", "model"
    if s.startswith(("if ", "elif ", "else:", "for ", "while ", "try:", "except", "with ", "return", "raise", "assert")):
        kw = s.split()[0].rstrip(":")
        return f"Control flow ({kw})", f"Controls execution flow with `{s[:90]}`.", "control"
    if "print(" in s or "log." in s:
        return "Log / print status", f"Emits runtime diagnostic output via `{s[:90]}`.", "output"
    if "=" in s and not s.startswith(("==", "!=")):
        lhs = s.split("=", 1)[0].strip()[:40]
        return f"Assign {lhs}", f"Computes and binds `{lhs}` using `{s[:90]}`.", "compute"
    return f"Execute {s[:50]}", f"Executes expression `{s[:100]}` as part of the surrounding block.", "compute"


def _build_codebase_map(doc: dict, max_chars: int = 4000) -> str:
    """Compact global map of the whole codebase (stable prompt prefix for vLLM prefix caching)."""
    cells = doc.get("cells") or []
    parts = [f"Document: {doc.get('title', 'Codebase')} ({doc.get('source_type')}, {doc['stats']['cells']} files/cells, {doc['stats']['code_lines']:,} LOC)"]
    ctx = (doc.get("doc_context") or "").strip()
    if ctx:
        parts.append("Context: " + " ".join(ctx.split())[:650])
    if len(cells) > 80:
        # Mega-repo digest: summarize packages/directories so prefix stays compact and cache-friendly
        by_dir: dict[str, list[dict]] = {}
        for c in cells:
            p = c.get("path") or c["label"]
            d = p.rsplit("/", 1)[0] if "/" in p else "(root)"
            by_dir.setdefault(d, []).append(c)
        parts.append(f"Packages ({len(by_dir)} dirs across {len(cells)} files):")
        for d, fl in sorted(by_dir.items(), key=lambda kv: -sum(len(x["lines"]) for x in kv[1]))[:45]:
            loc = sum(len(x["lines"]) for x in fl)
            sample = ", ".join((x.get("path") or x["label"]).rsplit("/", 1)[-1] for x in fl[:4])
            parts.append(f"  - {d}/ ({len(fl)} files, {loc:,} LOC): {sample}")
        return "\n".join(parts)[:max_chars]
    parts.append("Cells:")
    for c in cells:
        defs = [hdr[:55] for _, _, hdr in extract_outline(c["lines"], c.get("language") or "", max_items=4)]
        out_hint = ""
        if c.get("output"):
            first_out = next((x.strip() for x in c["output"].splitlines() if x.strip()), "")
            if first_out:
                out_hint = f" | out: {first_out[:70]}"
        def_s = f" | defs: {', '.join(defs)}" if defs else ""
        parts.append(f"  - [{c['index']:02d}] {c['label']} (L{c['start_line']}-L{c['end_line']}): {c['title'][:65]}{def_s}{out_hint}")
    text = "\n".join(parts)
    return text[:max_chars]


def _pick_model(hub, preferred_role: str) -> dict | None:
    """Choose the best live chat model for a role (prefers deep/reader, falls back to any live chat model)."""
    models = list(hub.store.models.values())
    if not models:
        return None
    # Exact served_name match first
    for m in models:
        if m.get("kind") == "chat" and (m.get("served_name") or "").lower() == preferred_role:
            return m
    # Name suffix match like "(deep)" or "(reader)"
    for m in models:
        if m.get("kind") == "chat" and f"({preferred_role})" in (m.get("name") or "").lower():
            return m
    # Any non-mock chat model
    for m in models:
        if m.get("kind") == "chat" and m.get("base_url"):
            return m
    return models[0]


# ---------------------------------------------------------------- Manager


class CodexManager:
    """Runs and persists 2-agent hierarchical Code Codex jobs."""

    def __init__(self, hub):
        self.hub = hub
        self.home = Path(hub.cfg.data_dir) / "codex"
        self.uploads = self.home / "_uploads"
        self.home.mkdir(parents=True, exist_ok=True)
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, dict] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self.cancel_flags: set[str] = set()
        self._remote: dict[str, dict] = {}  # cid -> cloud summary from HF dataset (codex/index.json)
        self._remote_ts: float = 0.0
        self._remote_err: str = ""
        self.repos = RepoCache(self.home / "_repos", token_of=lambda: hub.settings.get("git_token") or "")
        self.slots: dict[str, asyncio.Semaphore] = {}
        self.in_flight: dict[str, int] = {}
        self._bg_in_flight: dict[str, int] = {}
        self._interactive_active: int = 0
        self._bg_cond: asyncio.Condition | None = None
        self._last_disk_save: dict[str, float] = {}
        self._last_emit: dict[str, float] = {}
        self._find_index: dict[tuple[str, int], tuple[dict[str, set[str]], dict[str, list[str]]]] = {}
        self.explain_tasks: dict[str, asyncio.Task] = {}
        self.find_cache: dict[tuple[str, str], dict] = {}
        self._resume_on_start: list[str] = []
        self._load_existing()

    def start(self) -> None:
        """Warm cloud archive index in the background on boot so fresh boxes never start blank, and carry on
        with the analyses a hub restart interrupted."""
        if not self.hub.cfg.demo and self._sync_token():
            asyncio.get_running_loop().create_task(asyncio.to_thread(self.refresh_cloud, False))
        for cid in self._resume_on_start:
            if cid in self.jobs and self.jobs[cid].get("status") == "paused":
                self.resume(cid)
        self._resume_on_start = []

    def _job_dir(self, cid: str) -> Path:
        return self.home / cid

    def _artifact_path(self, cid: str) -> Path:
        return self._job_dir(cid) / "artifact.json"

    def _doc_path(self, cid: str) -> Path:
        return self._job_dir(cid) / "doc.json"

    def _html_path(self, cid: str) -> Path:
        return self._job_dir(cid) / "artifact.html"

    def _load_existing(self) -> None:
        if not self.home.is_dir():
            return
        for d in sorted(self.home.iterdir()):
            if not d.is_dir() or d.name.startswith("_"):
                continue
            p = d / "artifact.json"
            if not p.is_file():
                continue
            try:
                art = json.loads(p.read_text("utf-8"))
                cid = art.get("id") or d.name
                dp = d / "doc.json"
                if art.pop("_doc_external", False) and dp.is_file():
                    art["doc"] = json.loads(dp.read_text("utf-8"))
                if art.get("status") in ("running", "queued"):
                    # the hub restarted mid-run (a new link, an update): carry on by itself, a few times at most
                    art["status"] = "paused"
                    if int(art.get("auto_resumes") or 0) < 3:
                        art["auto_resumes"] = int(art.get("auto_resumes") or 0) + 1
                        art["note"] = "The hub restarted; picking up where it stopped..."
                        self._resume_on_start.append(cid)
                    else:
                        art["note"] = "The hub restarted during this analysis several times. Press Resume to continue."
                self.jobs[cid] = art
            except Exception:
                log.exception("Failed loading codex job %s", d.name)

    def _serialize_art(self, art: dict) -> str:
        """For mega-scale jobs (>25k LOC), write immutable doc.json once so checkpoints stay ~200 KB (<3 ms)."""
        cid = art["id"]
        doc = art.get("doc") or {}
        total_lines = (doc.get("stats") or {}).get("total_lines") or 0
        if total_lines > MEGA_LINES:
            dp = self._doc_path(cid)
            if not dp.is_file():
                dp.parent.mkdir(parents=True, exist_ok=True)
                tmp_d = dp.with_name(f"{dp.stem}.{os.getpid()}.{time.time_ns()}.tmp")
                tmp_d.write_text(json.dumps(doc, ensure_ascii=False), "utf-8")
                os.replace(tmp_d, dp)
            slim = {k: v for k, v in art.items() if k != "doc"}
            slim["_doc_external"] = True
            slim["doc"] = {"title": doc.get("title"), "source_type": doc.get("source_type"), "pages": doc.get("pages"),
                           "stats": doc.get("stats"), "repo": doc.get("repo"), "cells": []}
            return json.dumps(slim, ensure_ascii=False)
        return json.dumps(art, ensure_ascii=False)

    def _write_artifact_sync(self, cid: str, payload: str) -> None:
        d = self._job_dir(cid)
        d.mkdir(parents=True, exist_ok=True)
        p = self._artifact_path(cid)
        tmp = p.with_name(f"{p.stem}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(payload, "utf-8")
        os.replace(tmp, p)

    def _save(self, art: dict, emit: bool = True, *, force: bool = True) -> None:
        cid = art["id"]
        t_now = time.monotonic()
        art["updated"] = now()
        should_disk = force or (t_now - self._last_disk_save.get(cid, 0.0) >= SAVE_INTERVAL_S)
        if should_disk:
            self._last_disk_save[cid] = t_now
            self._write_artifact_sync(cid, self._serialize_art(art))
        if emit and (force or (t_now - self._last_emit.get(cid, 0.0) >= EMIT_INTERVAL_S)):
            self._last_emit[cid] = t_now
            self.hub.bus.emit("codex.updated", {"job": self._summary(art)}, ephemeral=True)

    async def _save_async(self, art: dict, emit: bool = True, *, force: bool = False) -> None:
        """Non-blocking debounced checkpoint so huge (100k-1M LOC) saves never stall concurrent vLLM batches."""
        cid = art["id"]
        t_now = time.monotonic()
        art["updated"] = now()
        if emit and (force or (t_now - self._last_emit.get(cid, 0.0) >= EMIT_INTERVAL_S)):
            self._last_emit[cid] = t_now
            self.hub.bus.emit("codex.updated", {"job": self._summary(art)}, ephemeral=True)
        if not force and (t_now - self._last_disk_save.get(cid, 0.0) < SAVE_INTERVAL_S):
            return
        self._last_disk_save[cid] = t_now
        total_lines = (art.get("doc") or {}).get("stats", {}).get("total_lines") or 0
        if total_lines > 8_000:
            payload = await asyncio.to_thread(self._serialize_art, art)
            await asyncio.to_thread(self._write_artifact_sync, cid, payload)
        else:
            self._write_artifact_sync(cid, self._serialize_art(art))

    def _summary(self, art: dict) -> dict:
        doc = art.get("doc") or {}
        stats = doc.get("stats") or {}
        return {
            "id": art["id"],
            "title": art.get("title") or doc.get("title") or "Untitled",
            "source_type": doc.get("source_type") or "pdf",
            "pages": doc.get("pages") or 0,
            "status": art.get("status") or "queued",
            "created": art.get("created") or 0,
            "updated": art.get("updated") or 0,
            "note": art.get("note") or "",
            "error": art.get("error") or "",
            "stats": stats,
            "agents": art.get("agents") or {},
            "counts": {
                "lines_done": len(art.get("line_explanations") or {}),
                "lines_total": stats.get("code_lines") or 0,
                "blocks": len(art.get("blocks") or []),
                "multiblocks": len(art.get("multiblocks") or []),
                "relations": len(art.get("relations") or []),
                "notes": len(art.get("notes") or []),
                "seen_blocks": len((art.get("seen") or {}).get("blocks") or []),
                "seen_cells": len((art.get("seen") or {}).get("cells") or []),
                "seen_files": len((art.get("seen") or {}).get("files") or []),
                "page_marks": len(art.get("page_marks") or []),
            },
            "latest_mark": (art.get("page_marks") or [None])[0],
            "repo": (doc.get("repo") or {}).get("url") or "",
            "files": len((doc.get("repo") or {}).get("files") or []),
            "seats": art.get("seats") or {},
            "has_html": self._html_path(art["id"]).is_file(),
            "on_box": True,
            "in_cloud": art["id"] in self._remote,
        }

    # ---------------------------------------------------------------- HF Cloud Archive (sabha-drive/codex/)

    def _sync(self):
        return getattr(getattr(self.hub, "drive", None), "sync", None)

    def _sync_token(self) -> str:
        s = self._sync()
        return s.token() if s else ""

    def _cloud_status(self) -> dict:
        s = self._sync()
        st = s.status() if s else {"linked": False, "repo": "", "has_token": False}
        return {
            "linked": bool(st.get("linked")),
            "repo": st.get("repo") or "",
            "has_token": bool(st.get("has_token")),
            "count": len(self._remote),
            "error": self._remote_err or st.get("error") or "",
        }

    def _cloud_mirror(self, art: dict) -> None:
        """Push artifact JSON, HTML, meta, and updated codex/index.json to private HF dataset in one commit."""
        if self.hub.cfg.demo:
            return
        sync = self._sync()
        if not sync or not sync.token():
            return
        cid = art["id"]
        meta = {**self._summary(art), "in_cloud": True, "on_box": False}
        self._remote[cid] = meta
        index_rows = sorted(self._remote.values(), key=lambda x: -(x.get("created") or 0))
        items: dict[str, object] = {
            f"codex/{cid}/meta.json": json.dumps(meta, indent=1, ensure_ascii=False).encode("utf-8"),
            f"codex/{cid}/artifact.json": self._artifact_path(cid),
            "codex/index.json": json.dumps(index_rows, indent=1, ensure_ascii=False).encode("utf-8"),
        }
        hp = self._html_path(cid)
        if hp.is_file():
            items[f"codex/{cid}/artifact.html"] = hp
        dp = self._doc_path(cid)
        if dp.is_file():
            items[f"codex/{cid}/doc.json"] = dp
        sync.mirror_later(items, f"sabha codex: {art.get('title') or cid}")

    def _cloud_delete(self, cid: str) -> None:
        """Remove a deleted Codex job from the HF cloud archive and update codex/index.json."""
        if self.hub.cfg.demo:
            return
        sync = self._sync()
        if not sync or not sync.token():
            return
        index_rows = sorted(self._remote.values(), key=lambda x: -(x.get("created") or 0))
        paths = [f"codex/{cid}/meta.json", f"codex/{cid}/artifact.json", f"codex/{cid}/artifact.html"]
        extra = {"codex/index.json": json.dumps(index_rows, indent=1, ensure_ascii=False).encode("utf-8")}
        if hasattr(sync, "delete_paths_later"):
            sync.delete_paths_later(paths, extra_adds=extra, message=f"sabha codex: remove {cid}")
        else:
            sync.mirror_later(extra, f"sabha codex: remove {cid}")

    def refresh_cloud(self, force: bool = False) -> dict:
        """Fetch codex/index.json from the owner's private HF dataset (cached 90s)."""
        if self.hub.cfg.demo:
            return self._cloud_status()
        sync = self._sync()
        if not sync or not sync.token():
            return self._cloud_status()
        if not force and time.time() - self._remote_ts < 90 and self._remote:
            return self._cloud_status()
        try:
            from .drive import _hf_symbols

            _, _, hf_hub_download = _hf_symbols()
            if not sync.state.get("linked"):
                sync.link()
            repo = sync.state.get("repo")
            if not repo:
                return self._cloud_status()
            tok = sync.token()
            cache_dir = self.home / "_cloud_cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            rows = []
            try:
                p = hf_hub_download(repo, "codex/index.json", repo_type="dataset", token=tok,
                                    local_dir=str(cache_dir), force_download=force)
                data = json.loads(Path(p).read_text("utf-8"))
                if isinstance(data, list):
                    rows = data
            except Exception:
                # Fallback: scan codex/*/meta.json if index.json has not been written yet
                api = sync.api()
                files = [f for f in api.list_repo_files(repo, repo_type="dataset") if re.fullmatch(r"codex/[^/]+/meta\.json", f)]
                for f in files[:40]:
                    try:
                        mp = hf_hub_download(repo, f, repo_type="dataset", token=tok, local_dir=str(cache_dir), force_download=force)
                        rows.append(json.loads(Path(mp).read_text("utf-8")))
                    except Exception:
                        continue
            next_map: dict[str, dict] = {}
            for r in rows:
                if isinstance(r, dict) and r.get("id"):
                    next_map[r["id"]] = {**r, "in_cloud": True}
            changed = set(next_map.keys()) != set(self._remote.keys())
            self._remote = next_map
            self._remote_ts = time.time()
            self._remote_err = ""
            if changed or next_map:
                try:
                    self.hub.bus.emit("codex.updated", {"cloud_count": len(next_map)}, ephemeral=True)
                except Exception:
                    pass
        except Exception as e:
            self._remote_err = str(e)[:220]
            log.warning("codex cloud refresh: %s", e)
        return self._cloud_status()

    def pull_from_cloud(self, cid: str) -> dict:
        """One-tap load: download a cloud Codex artifact straight onto this box and open it."""
        if cid in self.jobs:
            return self.get(cid)
        sync = self._sync()
        if not sync or not sync.token():
            raise ApiError(404, "no such codex job (cloud archive not linked)")
        from .drive import _hf_symbols

        _, _, hf_hub_download = _hf_symbols()
        if not sync.state.get("linked"):
            sync.link()
        repo = sync.state.get("repo")
        tok = sync.token()
        dest_dir = self._job_dir(cid)
        dest_dir.mkdir(parents=True, exist_ok=True)
        cache_dir = self.home / "_cloud_cache"
        try:
            ap = hf_hub_download(repo, f"codex/{cid}/artifact.json", repo_type="dataset", token=tok, local_dir=str(cache_dir))
            shutil.copy2(ap, self._artifact_path(cid))
        except Exception as e:
            raise ApiError(404, f"could not pull {cid} from cloud: {str(e)[:160]}") from None
        try:
            hp = hf_hub_download(repo, f"codex/{cid}/artifact.html", repo_type="dataset", token=tok, local_dir=str(cache_dir))
            shutil.copy2(hp, self._html_path(cid))
        except Exception:
            pass
        try:
            dp = hf_hub_download(repo, f"codex/{cid}/doc.json", repo_type="dataset", token=tok, local_dir=str(cache_dir))
            shutil.copy2(dp, self._doc_path(cid))
        except Exception:
            pass
        art = json.loads(self._artifact_path(cid).read_text("utf-8"))
        local_dp = self._doc_path(cid)
        if (art.pop("_doc_external", False) or not (art.get("doc") or {}).get("cells")) and local_dp.is_file():
            try:
                art["doc"] = json.loads(local_dp.read_text("utf-8"))
            except Exception:
                pass
        self.jobs[cid] = art
        self.hub.bus.emit("codex.updated", {"job": self._summary(art)}, ephemeral=True)
        return {**art, "has_html": self._html_path(cid).is_file(), "on_box": True, "in_cloud": True}

    def slim_view(self, art: dict, file_path: str = "") -> dict:
        """Return a fast lightweight payload for multi-file repos (>2500 LOC or >16 files): full metadata/blocks/relations + ONLY active file's code lines."""
        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        repo = doc.get("repo") or {}
        files = repo.get("files") or []
        # Only lazy-split multi-file GitHub repos (standalone PDFs/notebooks render all cells together in one scroll view!)
        if not files or len(files) <= 1:
            return art
        total_lines = (doc.get("stats") or {}).get("total_lines") or 0
        if len(cells) <= 16 and total_lines <= 2500:
            return art
        target_path = file_path or (files[0].get("path") if files else "")
        keep_indices: set[int] = set()
        if target_path and files:
            for f in files:
                if f.get("path") == target_path:
                    for ci in (f.get("cells") or []):
                        keep_indices.add(int(ci))
                    break
        if not keep_indices and cells:
            first_p = cells[0].get("path") or cells[0].get("label") or ""
            for c in cells:
                if (c.get("path") or c.get("label") or "") == first_p:
                    keep_indices.add(int(c.get("index", 0)))
                elif keep_indices:
                    break
        slim_cells = []
        keep_line_nos: set[str] = set()
        for c in cells:
            ci = int(c.get("index", 0))
            if ci in keep_indices:
                slim_cells.append(c)
                for ln in (c.get("lines") or []):
                    keep_line_nos.add(str(ln.get("n")))
            else:
                slim_cells.append({
                    k: v for k, v in c.items()
                    if k not in ("lines", "output", "rich_outputs", "markdown", "source", "code")
                } | {"lines": [], "_lazy": True})
        lex = art.get("line_explanations") or {}
        slim_lex = {k: v for k, v in lex.items() if k in keep_line_nos} if len(lex) > 400 else lex
        return {
            **art,
            "_slim": True,
            "doc": {**doc, "cells": slim_cells},
            "line_explanations": slim_lex,
        }

    def get_cells_slice(self, art: dict, *, file_path: str = "", indices: list[int] | None = None) -> dict:
        """Return full `cells` + matching `line_explanations` for a single file or list of cell indices."""
        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        want: set[int] = set(indices or [])
        if file_path:
            repo = doc.get("repo") or {}
            for f in (repo.get("files") or []):
                if f.get("path") == file_path:
                    for ci in (f.get("cells") or []):
                        want.add(int(ci))
                    break
            if not want:
                for c in cells:
                    if (c.get("path") or c.get("file_path") or c.get("label") or "") == file_path:
                        want.add(int(c.get("index", 0)))
        picked = [c for c in cells if int(c.get("index", -1)) in want]
        lex = art.get("line_explanations") or {}
        sub_lex: dict[str, object] = {}
        for c in picked:
            for ln in (c.get("lines") or []):
                k = str(ln.get("n"))
                if k in lex:
                    sub_lex[k] = lex[k]
        return {"cells": picked, "line_explanations": sub_lex}

    async def ensure_hydrated(self, cid: str) -> dict:
        """Ensure mega-scale cloud jobs (>25k LOC) have full `doc.cells` hydrated before serving or exporting `.sabha`."""
        art = await asyncio.to_thread(self.get_or_pull, cid)
        doc = art.get("doc") or {}
        if doc.get("cells"):
            return art
        # 1. Try local doc.json if it exists
        dp = self._doc_path(cid)
        if dp.is_file():
            try:
                full_doc = await asyncio.to_thread(lambda: json.loads(dp.read_text("utf-8")))
                if full_doc.get("cells"):
                    art["doc"] = full_doc
                    art.pop("_doc_external", None)
                    if cid in self.jobs:
                        self.jobs[cid]["doc"] = full_doc
                    return art
            except Exception:
                pass
        # 2. Re-hydrate source cells straight from GitHub if this was a mega-repo archived before doc.json mirroring
        repo = doc.get("repo") or {}
        repo_url = repo.get("url") or (
            f"https://github.com/{repo['owner']}/{repo['repo']}" if repo.get("owner") and repo.get("repo") else ""
        )
        repo_files = repo.get("files") or []
        if repo_url and repo_files:
            try:
                log.info("Re-hydrating %d repo files for mega-codex %s from %s", len(repo_files), cid, repo_url)
                scan = await self.repos.scan(repo_url)
                rec = self.repos.get(scan["id"])
                picks = [{"path": f["path"], "mode": f.get("mode", "map")} for f in repo_files if f.get("path")]
                rebuilt = await self.repos.build_doc(rec, picks)
                if rebuilt.get("cells"):
                    # Keep existing repo metadata & stats intact while restoring full cells
                    merged_doc = {**doc, "cells": rebuilt["cells"]}
                    if rebuilt.get("repo") and rebuilt["repo"].get("files"):
                        merged_doc["repo"] = {**repo, "files": rebuilt["repo"]["files"]}
                    art["doc"] = merged_doc
                    art.pop("_doc_external", None)
                    if cid in self.jobs:
                        self.jobs[cid]["doc"] = merged_doc
                        self.jobs[cid].pop("_doc_external", None)
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(dp.write_text, json.dumps(merged_doc, ensure_ascii=False), "utf-8")
                    self._cloud_mirror(self.jobs.get(cid, art))
                    log.info("Re-hydrated %d cells for %s", len(rebuilt["cells"]), cid)
            except Exception as e:
                log.warning("Could not re-hydrate mega-codex %s from GitHub: %s", cid, e)
        return art

    def list(self) -> dict:
        merged: dict[str, dict] = {}
        for cid, r in self._remote.items():
            rem = {**r, "in_cloud": True, "on_box": False}
            if rem.get("status") in ("running", "queued"):
                rem["status"] = "paused"
                ag = rem.get("agents")
                if isinstance(ag, dict):
                    rem["agents"] = {
                        k: ({**v, "status": "paused"} if isinstance(v, dict) and v.get("status") == "running" else v)
                        for k, v in ag.items()
                    }
            merged[cid] = rem
        for cid, a in self.jobs.items():
            merged[cid] = {**merged.get(cid, {}), **self._summary(a), "on_box": True, "in_cloud": cid in self._remote}
        items = sorted(merged.values(), key=lambda x: -(x.get("created") or 0))
        seats = self._seat_models()
        models = {
            "deep": (seats["deep"] or {}).get("name") or "",
            "reader": (seats["reader"] or {}).get("name") or "",
            "same": seats["deep"] is not None and seats["deep"] is seats["reader"],
            "demo": bool(self.hub.cfg.demo or self._all_mock()),
        }
        return {"jobs": items, "models": models, "cloud": self._cloud_status()}

    def get(self, cid: str) -> dict:
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        art.setdefault("notes", [])
        self._norm_seen(art)
        self._norm_marks(art)
        return {**art, "has_html": self._html_path(cid).is_file(), "on_box": True, "in_cloud": cid in self._remote}

    def get_or_pull(self, cid: str) -> dict:
        if cid in self.jobs:
            return self.get(cid)
        if cid in self._remote or self._sync_token():
            return self.pull_from_cloud(cid)
        raise ApiError(404, "no such codex job")

    def archive_overview(self) -> dict:
        """Unified cross-session work archive for the collapsible sidebar."""
        codex_list = self.list()
        desk_jobs = []
        try:
            desk_jobs = (self.hub.desk.list() or {}).get("jobs") or []
        except Exception:
            pass
        research_lib = []
        try:
            research_lib = (self.hub.library.list() or {}).get("reports") or []
        except Exception:
            pass
        drive_files = []
        try:
            drive_files = [
                f for f in ((self.hub.drive.list() or {}).get("files") or [])
                if os.path.splitext(f.get("name") or "")[1].lower() in (".pdf", ".ipynb", ".py", ".js", ".ts", ".md")
            ]
        except Exception:
            pass
        studies_list = []
        try:
            studies_list = self.hub.study.list() or []
        except Exception:
            pass
        web_research_list = []
        try:
            web_research_list = self.hub.web_research.list() or []
        except Exception:
            pass
        return {
            "codex": codex_list["jobs"],
            "studies": studies_list,
            "web_research": web_research_list,
            "desk": desk_jobs,
            "research": research_lib,
            "drive": drive_files[:30],
            "cloud": codex_list["cloud"],
        }

    def save_upload(self, filename: str, data: bytes) -> dict:
        if not data:
            raise ApiError(400, "empty upload")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ApiError(413, f"file too large (max {MAX_UPLOAD_BYTES // 2**20} MB)")
        safe = re.sub(r"[^A-Za-z0-9._\-() ]+", "_", os.path.basename(filename or "upload.pdf")).strip(" ._") or "upload.pdf"
        uid = new_id("up")
        dest = self.uploads / f"{uid}_{safe}"
        dest.write_bytes(data)
        return {"upload_id": uid, "name": safe, "path": str(dest), "bytes": len(data)}

    def _resolve_upload(self, upload_id: str) -> Path:
        for p in self.uploads.glob(f"{upload_id}_*"):
            if p.is_file():
                return p
        raise ApiError(404, "uploaded file not found")

    async def create_repo(self, body: dict) -> dict:
        """A job from a scanned GitHub repository: body {repo: {scan_id, files: [{path, mode: lines|map}]}, seats}."""
        spec = body.get("repo") or {}
        rec = self.repos.get(str(spec.get("scan_id") or ""))
        doc = await self.repos.build_doc(rec, list(spec.get("files") or []))
        return self.create({"seats": body.get("seats")}, start=False, doc=doc)

    def create(self, body: dict, *, start: bool = True, doc: dict | None = None) -> dict:
        """Create a Codex job from upload_id, drive_file, path, pasted code (or a built repo doc), then start both agents."""
        title = str(body.get("title") or "").strip()[:140]
        cell_start = body.get("cell_start")
        cell_end = body.get("cell_end")

        if doc is not None:
            pass
        elif body.get("upload_id"):
            src = self._resolve_upload(str(body["upload_id"]))
            doc = extract_file(src, title=title or src.name.split("_", 1)[-1])
        elif body.get("drive_file"):
            e = self.hub.drive.get(str(body["drive_file"]))
            p = self.hub.drive.path_of(e)
            doc = extract_file(p, title=title or e["name"])
        elif body.get("path"):
            p = Path(str(body["path"])).expanduser()
            if not p.is_file():
                raise ApiError(404, f"file not found: {p}")
            doc = extract_file(p, title=title or p.name)
        elif body.get("code"):
            doc = extract_text(str(body["code"]), title=title or "Pasted code", language=str(body.get("language") or "python"))
        else:
            raise ApiError(400, "provide upload_id, drive_file, path, or code")

        if not doc.get("cells"):
            raise ApiError(400, "no code cells or code listings were found in this document")

        # Optional cell range slicing (handy for testing a slice of a huge 161-page PDF first!)
        if cell_start is not None or cell_end is not None:
            cs = max(0, int(cell_start or 0))
            ce = int(cell_end) if cell_end is not None else len(doc["cells"]) - 1
            sliced = [c for c in doc["cells"] if cs <= c["index"] <= ce]
            if not sliced:
                raise ApiError(400, f"no cells in range {cs}..{ce}")
            # Re-number cleanly while keeping original labels
            gline = 1
            code_lines = 0
            with_out = 0
            for idx, c in enumerate(sliced):
                c["index"] = idx
                c["start_line"] = gline
                for cl_i, ln in enumerate(c["lines"], start=1):
                    ln["n"] = gline
                    ln["cell_line"] = cl_i
                    if ln["text"].strip():
                        code_lines += 1
                    gline += 1
                c["end_line"] = gline - 1
                if c.get("output"):
                    with_out += 1
            doc["cells"] = sliced
            doc["stats"] = {
                "cells": len(sliced),
                "total_lines": gline - 1,
                "code_lines": code_lines,
                "cells_with_output": with_out,
            }

        seats = body.get("seats") if isinstance(body.get("seats"), dict) else {}
        seats = {
            "line_explainer": seats.get("line_explainer") if seats.get("line_explainer") in SEATS else "auto",
            "architect": seats.get("architect") if seats.get("architect") in SEATS else "auto",
        }
        explain_total = doc["stats"].get("explain_lines", doc["stats"]["code_lines"])
        code_cells_total = doc["stats"].get("code_cells", doc["stats"]["cells"])
        map_cells_total = doc["stats"].get("map_cells", code_cells_total)
        browse_only = (explain_total == 0 and map_cells_total == 0)
        cid = new_id("cx")
        art = {
            "id": cid,
            "title": doc["title"],
            "status": "done" if browse_only else "queued",
            "created": now(),
            "updated": now(),
            "note": "Opened in GitHub browse mode (explanations off). Tap Explain every line or Ask AI anytime." if browse_only else "",
            "error": "",
            "doc": doc,
            "seats": seats,
            "agents": {
                "line_explainer": {
                    "name": "Vyakhya",
                    "role": "Line-by-Line Explainer",
                    "model": "",
                    "status": "off" if (browse_only or not explain_total) else "queued",
                    "done": 0,
                    "total": explain_total,
                    "detail": "Waiting to start" if (explain_total and not browse_only) else "No file is set to line by line",
                },
                "architect": {
                    "name": "Rachana",
                    "role": "Multi-Pass Block & Multi-Block Architect",
                    "model": "",
                    "status": "off" if browse_only else "queued",
                    "pass": 0,
                    "total_passes": 3,
                    "done": 0,
                    "total": map_cells_total,
                    "detail": "Browse mode (GitHub view)" if browse_only else "Waiting to start",
                },
            },
            "line_explanations": {},  # str(global_line_n) -> {short, detail, role}
            "blocks": [],             # list of functional brackets (Pass 1 + enriched in Pass 2/3)
            "multiblocks": [],        # list of nested Multi-Blocks (Pass 2)
            "relations": [],          # list of cross-block relationships (Pass 2 + Pass 3)
            "architecture": None,     # global headline, summary, layers (Pass 2)
            "notes": [],              # reader's anchored ideas/change notes for frontier AI export
            "seen": {"blocks": [], "cells": [], "files": []},  # reader's done/seen checkmarks
            "page_marks": [],         # reader's bookmarked pages / cells / blocks ("where I left off")
            "pass1_done_cells": [],   # checkpoint for resume
            "pass1_state": "",        # rolling forward-pass state
            "pass2_done": False,
            "pass3_done": False,
        }
        self.jobs[cid] = art
        self._save(art)
        if start and not browse_only:
            self._launch(cid)
        return self._summary(art)

    def _launch(self, cid: str) -> None:
        self.cancel_flags.discard(cid)
        if cid in self.tasks and not self.tasks[cid].done():
            return
        t = asyncio.get_running_loop().create_task(self._run_job(cid))
        self.tasks[cid] = t
        t.add_done_callback(lambda _: self.tasks.pop(cid, None))

    def stop(self, cid: str) -> dict:
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        self.cancel_flags.add(cid)
        t = self.tasks.get(cid)
        if t and not t.done():
            t.cancel()
        if art.get("status") in ("queued", "running"):
            art["status"] = "paused"
            art["note"] = "Paused by user. Partial results are saved and browsable."
            self._save(art)
        return self._summary(art)

    def resume(self, cid: str) -> dict:
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        if art.get("status") == "running":
            return self._summary(art)
        art["status"] = "queued"
        art["error"] = ""
        art["note"] = "Resuming from checkpoint..."
        self._save(art)
        self._launch(cid)
        return self._summary(art)

    def remap(self, cid: str) -> dict:
        """Redo Rachana's map (Pass 2 + 3 and the code links) over the blocks already found; line explanations stay."""
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        if art.get("status") in ("queued", "running"):
            raise ApiError(409, "this analysis is still running; pause it first")
        if not art.get("blocks"):
            raise ApiError(409, "there are no blocks to map yet; press Resume instead")
        art.update({"pass2_done": False, "pass3_done": False, "multiblocks": [], "relations": [], "architecture": None,
                    "status": "queued", "error": "", "note": "Rebuilding the map from the blocks already found"})
        art.pop("code_relations", None)
        art.pop("file_links", None)
        for b in art["blocks"]:
            b.update({"multiblock_id": "", "codebase_role": "", "upstream": [], "downstream": []})
        ag = art["agents"]["architect"]
        ag.update({"status": "queued", "pass": 2, "detail": "Waiting to rebuild the map", "used": {}})
        self._save(art)
        self._launch(cid)
        return self._summary(art)

    async def delete(self, cid: str) -> None:
        in_local = cid in self.jobs
        in_remote = cid in self._remote
        if not in_local and not in_remote:
            raise ApiError(404, "no such codex job")
        self.cancel_flags.add(cid)
        et = self.explain_tasks.pop(cid, None)
        if et and not et.done():
            et.cancel()
        if in_local:
            self.stop(cid)
            self.jobs.pop(cid, None)
        self._remote.pop(cid, None)
        d = self._job_dir(cid)
        if d.is_dir():
            await asyncio.to_thread(shutil.rmtree, d, True)
        if in_remote:
            self._cloud_delete(cid)
        self.hub.bus.emit("codex.removed", {"id": cid}, ephemeral=True)

    def rename(self, cid: str, title: str) -> dict:
        """Rename a Codex analysis persistently on disk and in the HF cloud archive."""
        clean = " ".join(str(title or "").split()).strip()[:140]
        if not clean:
            raise ApiError(400, "title cannot be empty")
        art = self.jobs.get(cid)
        if art is None:
            if cid in self._remote:
                art = self.get_or_pull(cid)
            else:
                raise ApiError(404, "no such codex job")
        art["title"] = clean
        if isinstance(art.get("doc"), dict):
            art["doc"]["title"] = clean
        if cid in self._remote:
            self._remote[cid]["title"] = clean
        self._save(art, emit=True, force=True)
        # Re-render cached HTML export if present so its title matches too
        hp = self._html_path(cid)
        if hp.is_file():
            try:
                hp.write_text(render_html(art), "utf-8")
            except Exception:
                pass
        self._cloud_mirror(art)
        return self._summary(art)

    # ---------------------------------------------------------------- remove / clear code explanations

    def clear_explanations(self, cid: str, cells: list | None = None) -> dict:
        """Remove line explanations for specific cells (files) or the entire analysis."""
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        et = self.explain_tasks.pop(cid, None)
        if et and not et.done():
            et.cancel()
        all_cells = art["doc"].get("cells") or []
        idx = {c["index"]: c for c in all_cells}
        if cells:
            target_idxs = {int(x) for x in cells if str(x).isdigit() and int(x) in idx}
        else:
            target_idxs = set(idx.keys())
        if not target_idxs:
            raise ApiError(400, "no matching files or cells to clear")
        lex = art.setdefault("line_explanations", {})
        removed = 0
        for ci in target_idxs:
            c = idx[ci]
            c["explain"] = False
            for ln in c.get("lines") or []:
                if lex.pop(str(ln["n"]), None) is not None:
                    removed += 1
        for f in (art["doc"].get("repo") or {}).get("files") or []:
            fcells = f.get("cells") or []
            if fcells and all(ci in target_idxs for ci in fcells):
                f["mode"] = "map"
        q = [ci for ci in (art.get("explain_queue") or []) if ci not in target_idxs]
        art["explain_queue"] = q
        ag = art["agents"]["line_explainer"]
        ag["total"] = self._explain_total(art)
        ag["done"] = len(lex)
        art["doc"]["stats"]["explain_lines"] = ag["total"]
        if ag["total"] == 0:
            ag["status"] = "off"
            ag["detail"] = "Explanations removed. Open any file and tap Explain every line to add them back."
        else:
            ag["status"] = "done" if ag["done"] >= ag["total"] else ag.get("status", "done")
            ag["detail"] = f"{ag['done']:,}/{ag['total']:,} lines explained"
        self._save(art)
        self._cloud_mirror(art)
        return {**self._summary(art), "removed": removed}

    # ---------------------------------------------------------------- anchored codebase ideas & frontier export

    def _snippet_for(self, art: dict, *, file_path: str = "", line_start: int | None = None,
                     line_end: int | None = None, global_line: int | None = None,
                     block_id: str = "") -> dict:
        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        is_repo = doc.get("source_type") == "repo"
        blocks = art.get("blocks") or []
        mbs = {m["id"]: m for m in (art.get("multiblocks") or [])}
        blk = next((b for b in blocks if b["id"] == block_id), None) if block_id else None
        cell = None
        if blk is not None:
            cell = next((c for c in cells if c["index"] == blk.get("cell_index")), None)
        if cell is None and global_line is not None:
            cell = next((c for c in cells if c["start_line"] <= global_line <= c["end_line"]), None)
        if cell is None and file_path:
            cell = next((c for c in cells if (c.get("path") or c.get("label")) == file_path), None)

        resolved_file = file_path or ((cell.get("path") or cell.get("label")) if cell else "")
        lang = (cell.get("language") if cell else "") or ""
        off = (cell["start_line"] - 1) if (cell and is_repo) else 0

        gs, ge = None, None
        if global_line is not None:
            gs = ge = int(global_line)
        elif blk is not None and line_start is None:
            gs, ge = int(blk["start_line"]), int(blk["end_line"])
        elif cell is not None and line_start is not None:
            ls = int(line_start)
            le = int(line_end if line_end is not None else ls)
            gs, ge = ls + off, le + off
        if blk is None and gs is not None:
            blk = next((b for b in blocks if b["start_line"] <= gs <= b["end_line"]), None)
        if cell is None and blk is not None:
            cell = next((c for c in cells if c["index"] == blk.get("cell_index")), None)
            if cell:
                resolved_file = resolved_file or (cell.get("path") or cell.get("label") or "")
                lang = lang or (cell.get("language") or "")
                off = (cell["start_line"] - 1) if is_repo else 0

        local_s = (gs - off) if gs is not None else line_start
        local_e = (ge - off) if ge is not None else line_end
        snippet = ""
        if cell is not None and gs is not None and ge is not None:
            ctx_pad = 2 if (ge - gs) <= 6 else 1
            win_s = max(cell["start_line"], gs - ctx_pad)
            win_e = min(cell["end_line"], min(ge + ctx_pad, gs + 28))
            rows = []
            for ln in cell.get("lines") or []:
                n = ln["n"]
                if win_s <= n <= win_e:
                    mark = ">>>" if gs <= n <= ge else "   "
                    rows.append(f"{mark} {n - off:4d} | {ln['text']}")
            if ge > win_e:
                rows.append(f"    ... ({ge - win_e} more lines in block)")
            snippet = "\n".join(rows)

        mb = mbs.get(blk.get("multiblock_id") or "") if blk else None
        return {
            "file": resolved_file,
            "lang": lang,
            "line_start": local_s,
            "line_end": local_e,
            "global_line": gs,
            "block_id": blk["id"] if blk else "",
            "block_title": blk.get("title") or "" if blk else "",
            "block_purpose": blk.get("core_purpose") or "" if blk else "",
            "system_title": mb.get("title") or "" if mb else "",
            "code_snippet": snippet,
        }

    def list_notes(self, cid: str) -> dict:
        art = self.get_or_pull(cid)
        return {"id": cid, "title": art.get("title") or "", "notes": list(art.get("notes") or [])}

    def add_note(self, cid: str, body: dict) -> dict:
        art = self.jobs.get(cid)
        if art is None:
            art = self.get_or_pull(cid)
            art = self.jobs[cid]
        text = str(body.get("text") or "").strip()
        if not text:
            raise ApiError(400, "write an idea or note first")
        scope = str(body.get("scope") or "codebase").strip().lower()
        if scope not in ("line", "block", "file", "codebase"):
            scope = "codebase"
        kind = str(body.get("kind") or "idea").strip().lower()
        if kind not in ("idea", "change", "bug", "question"):
            kind = "idea"
        def _opt_int(v):
            try:
                return int(v) if v is not None and str(v).strip() != "" else None
            except (TypeError, ValueError):
                return None
        ctx = self._snippet_for(
            art,
            file_path=str(body.get("file") or "").strip(),
            line_start=_opt_int(body.get("line_start")),
            line_end=_opt_int(body.get("line_end")),
            global_line=_opt_int(body.get("global_line")),
            block_id=str(body.get("block_id") or "").strip(),
        )
        note = {
            "id": new_id("nt"),
            "created": now(),
            "updated": now(),
            "scope": scope,
            "kind": kind,
            "text": text[:6000],
            **ctx,
        }
        art.setdefault("notes", []).append(note)
        self._save(art)
        self._cloud_mirror(art)
        return note

    def update_note(self, cid: str, nid: str, body: dict) -> dict:
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        note = next((n for n in (art.get("notes") or []) if n.get("id") == nid), None)
        if note is None:
            raise ApiError(404, "no such note")
        if "text" in body:
            t = str(body.get("text") or "").strip()
            if not t:
                raise ApiError(400, "note text cannot be empty")
            note["text"] = t[:6000]
        if "kind" in body and str(body["kind"]).lower() in ("idea", "change", "bug", "question"):
            note["kind"] = str(body["kind"]).lower()
        note["updated"] = now()
        self._save(art)
        self._cloud_mirror(art)
        return note

    def delete_note(self, cid: str, nid: str) -> None:
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        notes = art.get("notes") or []
        before = len(notes)
        art["notes"] = [n for n in notes if n.get("id") != nid]
        if len(art["notes"]) == before:
            raise ApiError(404, "no such note")
        self._save(art)
        self._cloud_mirror(art)

    @staticmethod
    def _norm_seen(art: dict) -> dict:
        raw = art.get("seen")
        if not isinstance(raw, dict):
            raw = {}
        blocks = sorted({str(x) for x in (raw.get("blocks") or []) if str(x).strip()})
        cells = []
        for x in (raw.get("cells") or []):
            try:
                cells.append(int(x))
            except (TypeError, ValueError):
                pass
        cells = sorted(set(cells))
        files = sorted({str(x) for x in (raw.get("files") or []) if str(x).strip()})
        out = {"blocks": blocks, "cells": cells, "files": files}
        art["seen"] = out
        return out

    def set_seen(self, cid: str, body: dict) -> dict:
        """Mark or unmark blocks, cells, files, or systems as seen/done and persist."""
        art = self.jobs.get(cid)
        if art is None:
            self.get_or_pull(cid)
            art = self.jobs[cid]
        seen = self._norm_seen(art)
        bset = set(seen["blocks"])
        cset = set(seen["cells"])
        fset = set(seen["files"])

        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        blocks = art.get("blocks") or []
        mbs = art.get("multiblocks") or []
        is_repo = doc.get("source_type") == "repo"
        cascade = body.get("cascade", True) is not False

        def cell_file(c: dict) -> str:
            return str(c.get("path") or c.get("label") or "").split(" · ")[0]

        blocks_by_cell: dict[int, list[str]] = {}
        block_to_cell: dict[str, int] = {}
        for b in blocks:
            ci = b.get("cell_index")
            bid = str(b.get("id") or "")
            if ci is not None and bid:
                blocks_by_cell.setdefault(int(ci), []).append(bid)
                block_to_cell[bid] = int(ci)

        cells_by_file: dict[str, list[int]] = {}
        cell_to_file: dict[int, str] = {}
        for c in cells:
            ci = int(c["index"])
            fp = cell_file(c)
            if fp:
                cells_by_file.setdefault(fp, []).append(ci)
                cell_to_file[ci] = fp

        explicit_done = body.get("done")
        done_val = bool(explicit_done) if explicit_done is not None else None

        touched_cells: set[int] = set()
        touched_files: set[str] = set()

        # 1. System / multiblock toggle
        mb_id = str(body.get("multiblock_id") or body.get("system_id") or "").strip()
        if mb_id:
            mb = next((m for m in mbs if str(m.get("id")) == mb_id), None)
            mb_bids = [str(x) for x in (mb.get("block_ids") or []) if str(x)] if mb else []
            if mb_bids:
                want = (not all(x in bset for x in mb_bids)) if done_val is None else done_val
                for bid in mb_bids:
                    if want:
                        bset.add(bid)
                    else:
                        bset.discard(bid)
                    if bid in block_to_cell:
                        touched_cells.add(block_to_cell[bid])

        # 2. File toggle(s)
        req_files = []
        if body.get("file"):
            req_files.append(str(body["file"]).strip())
        if isinstance(body.get("files"), list):
            req_files.extend(str(x).strip() for x in body["files"] if str(x).strip())
        for fp in req_files:
            f_cells = cells_by_file.get(fp, [])
            f_bids = [bid for ci in f_cells for bid in blocks_by_cell.get(ci, [])]
            cur_done = (fp in fset) or (bool(f_bids) and all(bid in bset for bid in f_bids)) or (not f_bids and bool(f_cells) and all(ci in cset for ci in f_cells))
            want = (not cur_done) if done_val is None else done_val
            if want:
                fset.add(fp)
            else:
                fset.discard(fp)
            if cascade:
                for ci in f_cells:
                    if want:
                        cset.add(ci)
                    else:
                        cset.discard(ci)
                for bid in f_bids:
                    if want:
                        bset.add(bid)
                    else:
                        bset.discard(bid)

        # 3. Cell toggle(s)
        req_cells = []
        if body.get("cell_index") is not None and str(body.get("cell_index")).strip() != "":
            req_cells.append(int(body["cell_index"]))
        if isinstance(body.get("cell_indices"), list):
            for x in body["cell_indices"]:
                try:
                    req_cells.append(int(x))
                except (TypeError, ValueError):
                    pass
        for ci in req_cells:
            c_bids = blocks_by_cell.get(ci, [])
            cur_done = (ci in cset) or (bool(c_bids) and all(bid in bset for bid in c_bids))
            want = (not cur_done) if done_val is None else done_val
            if want:
                cset.add(ci)
            else:
                cset.discard(ci)
            if cascade:
                for bid in c_bids:
                    if want:
                        bset.add(bid)
                    else:
                        bset.discard(bid)
            if ci in cell_to_file:
                touched_files.add(cell_to_file[ci])

        # 4. Block toggle(s)
        req_blocks = []
        if body.get("block_id"):
            req_blocks.append(str(body["block_id"]).strip())
        if isinstance(body.get("block_ids"), list):
            req_blocks.extend(str(x).strip() for x in body["block_ids"] if str(x).strip())
        for bid in req_blocks:
            want = (bid not in bset) if done_val is None else done_val
            if want:
                bset.add(bid)
            else:
                bset.discard(bid)
            if bid in block_to_cell:
                touched_cells.add(block_to_cell[bid])

        # Reconcile parent cells & files when blocks/cells changed
        for ci in touched_cells:
            c_bids = blocks_by_cell.get(ci, [])
            if c_bids:
                if all(bid in bset for bid in c_bids):
                    cset.add(ci)
                else:
                    cset.discard(ci)
            if ci in cell_to_file:
                touched_files.add(cell_to_file[ci])
        if is_repo:
            for fp in touched_files:
                f_cells = cells_by_file.get(fp, [])
                if f_cells:
                    if all(ci in cset for ci in f_cells):
                        fset.add(fp)
                    else:
                        fset.discard(fp)

        art["seen"] = {"blocks": sorted(bset), "cells": sorted(cset), "files": sorted(fset)}
        art["updated"] = now()
        self._save(art)
        self._cloud_mirror(art)
        return {"seen": art["seen"], "counts": self._summary(art)["counts"]}

    @staticmethod
    def _norm_marks(art: dict) -> list[dict]:
        raw = art.get("page_marks")
        if not isinstance(raw, list):
            raw = []
        clean = [m for m in raw if isinstance(m, dict) and m.get("key")]
        art["page_marks"] = clean
        return clean

    def toggle_mark(self, cid: str, body: dict) -> dict:
        """Bookmark/unbookmark a page, cell, block, or file so the reader can jump straight back to where they left off."""
        art = self.jobs.get(cid)
        if art is None:
            self.get_or_pull(cid)
            art = self.jobs[cid]
        marks = list(self._norm_marks(art))
        if body.get("clear_all"):
            art["page_marks"] = []
            art["updated"] = now()
            self._save(art)
            self._cloud_mirror(art)
            return {"page_marks": [], "counts": self._summary(art)["counts"]}

        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        blocks = art.get("blocks") or []
        by_cell = {int(c["index"]): c for c in cells if "index" in c}
        by_blk = {str(b["id"]): b for b in blocks if b.get("id")}

        block_id = str(body.get("block_id") or "").strip()
        cell_index = body.get("cell_index")
        if cell_index is not None and str(cell_index).strip() != "":
            try:
                cell_index = int(cell_index)
            except (TypeError, ValueError):
                cell_index = None
        else:
            cell_index = None
        file_path = str(body.get("file") or "").strip()

        blk = by_blk.get(block_id) if block_id else None
        if blk and cell_index is None and blk.get("cell_index") is not None:
            cell_index = int(blk["cell_index"])
        cell = by_cell.get(cell_index) if cell_index is not None else None
        if cell is None and file_path:
            cell = next((c for c in cells if str(c.get("path") or c.get("label") or "").split(" · ")[0] == file_path), None)
            if cell is not None and cell_index is None:
                cell_index = int(cell["index"])
        if not file_path and cell is not None:
            file_path = str(cell.get("path") or cell.get("label") or "").split(" · ")[0]

        page = body.get("page")
        if page is None and cell is not None and cell.get("page_start") is not None:
            page = cell.get("page_start")
        try:
            page = int(page) if page is not None else None
        except (TypeError, ValueError):
            page = None

        key = str(body.get("key") or "").strip()
        if not key:
            if block_id:
                key = f"blk:{block_id}"
            elif cell_index is not None and doc.get("source_type") != "repo":
                key = f"cell:{cell_index}"
            elif file_path:
                key = f"file:{file_path}"
            elif cell_index is not None:
                key = f"cell:{cell_index}"
            else:
                raise ApiError(400, "specify block_id, cell_index, or file to mark")

        explicit = body.get("marked")
        exists = any(m.get("key") == key for m in marks)
        want = (not exists) if explicit is None else bool(explicit)

        marks = [m for m in marks if m.get("key") != key]
        if want:
            label = str(body.get("label") or "").strip()
            if not label:
                if blk:
                    pg = f" · p.{page}" if page and doc.get("source_type") != "repo" else ""
                    label = f"{blk['id']} {blk.get('title') or ''}{pg}".strip()
                elif doc.get("source_type") == "repo" and file_path:
                    label = file_path.split("/")[-1]
                elif cell is not None:
                    pg = f" · p.{page}" if page else ""
                    label = f"{cell.get('label') or f'Cell {cell_index}'}{pg}".strip()
                else:
                    label = file_path or f"Cell {cell_index}"
            marks.insert(0, {
                "key": key,
                "cell_index": cell_index,
                "page": page,
                "file": file_path,
                "block_id": block_id,
                "label": label[:120],
                "ts": now(),
            })

        art["page_marks"] = marks[:60]
        art["updated"] = now()
        self._save(art)
        self._cloud_mirror(art)
        return {"page_marks": art["page_marks"], "counts": self._summary(art)["counts"]}

    def render_ideas_markdown(self, art: dict) -> str:
        """Render a frontier-AI-ready marked Markdown change/idea spec anchored to exact files, blocks & lines."""
        doc = art.get("doc") or {}
        repo = doc.get("repo") or {}
        arch = art.get("architecture") or {}
        notes = art.get("notes") or []
        by_block = {b["id"]: b for b in (art.get("blocks") or [])}
        kind_tag = {"idea": "IDEA", "change": "CHANGE", "bug": "BUG", "question": "QUESTION"}

        lines = [f"# Codebase Change & Idea Spec — {art.get('title') or doc.get('title') or 'Codebase'}", ""]
        lines.append("> Generated from **Sabha Code Codex**. Each item below is anchored to its exact file, line span, block, and code context so you can hand this document directly to a frontier coding model to plan and apply the changes.")
        lines.append("")
        lines.append("## Codebase Context")
        if repo.get("url"):
            lines.append(f"- **Repository:** {repo['url']}")
        if repo.get("ref") or repo.get("sha"):
            lines.append(f"- **Ref / Commit:** `{repo.get('ref') or ''}` @ `{str(repo.get('sha') or '')[:12]}`")
        stats = doc.get("stats") or {}
        lines.append(f"- **Analyzed Scope:** {stats.get('files') or stats.get('cells') or 0} files/cells · {stats.get('total_lines') or 0:,} lines · {len(art.get('blocks') or [])} blocks · {len(art.get('multiblocks') or [])} systems")
        if arch.get("headline"):
            lines.append(f"- **Architecture:** {arch['headline']}")
        if arch.get("summary"):
            lines.append("")
            lines.append(arch["summary"])
        lines.append("")

        if not notes:
            lines.append("## Marked Ideas")
            lines.append("")
            lines.append("_No ideas have been written for this codebase yet._")
            return "\n".join(lines) + "\n"

        # Group: codebase-wide first, then by file path
        grouped: dict[str, list[dict]] = {}
        for n in notes:
            key = n.get("file") or "(Codebase-wide)"
            grouped.setdefault(key, []).append(n)

        lines.append(f"## Index of Marked Items ({len(notes)})")
        lines.append("")
        idx_num = 1
        ordered_groups = sorted(grouped.items(), key=lambda kv: ("" if kv[0] == "(Codebase-wide)" else kv[0]))
        for grp, items in ordered_groups:
            for n in items:
                tag = kind_tag.get(n.get("kind") or "idea", "IDEA")
                loc = grp
                if n.get("line_start") is not None:
                    le = n.get("line_end")
                    span = f"L{n['line_start']}" if (le is None or le == n["line_start"]) else f"L{n['line_start']}–L{le}"
                    loc += f" ({span})"
                if n.get("block_id"):
                    loc += f" · {n['block_id']} {n.get('block_title') or ''}".rstrip()
                first_line = (n.get("text") or "").splitlines()[0][:110]
                lines.append(f"{idx_num}. **[{tag}]** `{loc}` — {first_line}")
                idx_num += 1
        lines.append("")

        lines.append("## Detailed Marked Locations & Instructions")
        lines.append("")
        idx_num = 1
        for grp, items in ordered_groups:
            lines.append(f"### `{grp}`")
            lines.append("")
            for n in items:
                tag = kind_tag.get(n.get("kind") or "idea", "IDEA")
                meta_parts = [f"**Type:** `{tag}`", f"**Scope:** `{n.get('scope') or 'codebase'}`"]
                if n.get("file"):
                    meta_parts.append(f"**File:** `{n['file']}`")
                if n.get("line_start") is not None:
                    le = n.get("line_end")
                    span = f"L{n['line_start']}" if (le is None or le == n["line_start"]) else f"L{n['line_start']}–L{le}"
                    meta_parts.append(f"**Lines:** `{span}`")
                if n.get("block_id"):
                    meta_parts.append(f"**Block:** `{n['block_id']}` ({n.get('block_title') or ''})")
                if n.get("system_title"):
                    meta_parts.append(f"**System:** {n['system_title']}")
                lines.append(f"#### {idx_num}. [{tag}] {n.get('block_title') or n.get('file') or 'Codebase Idea'}")
                lines.append(" · ".join(meta_parts))
                lines.append("")
                lines.append("**Author's Idea / Requested Change:**")
                for ln in (n.get("text") or "").splitlines():
                    lines.append(f"> {ln}")
                lines.append("")
                if n.get("code_snippet"):
                    lang = n.get("lang") or ""
                    lines.append("**Anchored Code Context** (`>>>` marks the target line(s)):")
                    lines.append(f"```{lang}")
                    lines.append(n["code_snippet"])
                    lines.append("```")
                    lines.append("")
                blk = by_block.get(n.get("block_id") or "")
                if blk:
                    if blk.get("core_purpose"):
                        lines.append(f"- **Block purpose:** {blk['core_purpose']}")
                    ups = [f"`{r['id']}` ({r['title']})" for r in (blk.get("upstream") or [])[:5]]
                    dns = [f"`{r['id']}` ({r['title']})" for r in (blk.get("downstream") or [])[:5]]
                    if ups:
                        lines.append(f"- **Upstream dependencies:** {', '.join(ups)}")
                    if dns:
                        lines.append(f"- **Downstream consumers:** {', '.join(dns)}")
                    lines.append("")
                idx_num += 1

        lines.append("## Instructions for Frontier Coding Model")
        lines.append("")
        lines.append("Please review each marked item above in its exact file, line span, and dependency context:")
        lines.append("1. Verify the current implementation around every `>>>` anchor before editing.")
        lines.append("2. Propose or apply concrete, minimal, clean changes addressing every `[CHANGE]`, `[IDEA]`, and `[BUG]` item.")
        lines.append("3. Check listed upstream/downstream blocks so interfaces and invariants stay intact.")
        lines.append("4. Answer any `[QUESTION]` items inline with concrete file/line references.")
        return "\n".join(lines) + "\n"

    async def close(self) -> None:
        for t in list(self.explain_tasks.values()):
            t.cancel()
        for cid, t in list(self.tasks.items()):
            self.cancel_flags.add(cid)
            t.cancel()

    def _emit_run(self, art: dict, agent_id: str, ev_type: str, data: dict) -> None:
        self.hub.bus.emit(ev_type, data, agent_id=agent_id, mission_id=f"codex:{art['id']}")

    # ---------------------------------------------------------------- models: two seats, any combination
    #
    # A box serves up to two chat models, "deep" and "reader" (the same weights on two GPUs in the dual preset,
    # or two different models). Each agent has a home seat: Vyakhya reader, Rachana deep. In "auto" a call
    # borrows the other model when its own has no free slot, so whichever model is idle does the work. A pinned
    # seat never borrows. With one model loaded both seats are that model; with none, Codex waits for one.

    @staticmethod
    def _span(art: dict, b: dict) -> str:
        """'L12-40' for a block: lines counted inside its own file for a repo (what the user sees), else as stored."""
        off = 0
        if art["doc"].get("source_type") == "repo":
            c = next((x for x in art["doc"]["cells"] if x["index"] == b.get("cell_index")), None)
            off = c["start_line"] - 1 if c else 0
        return f"L{b['start_line'] - off}-{b['end_line'] - off}"

    def _seat_models(self) -> dict:
        deep = _pick_model(self.hub, "deep")
        reader = _pick_model(self.hub, "reader")
        return {"deep": deep or reader, "reader": reader or deep}

    def _home_seat(self, art: dict, agent: str) -> str:
        pin = (art.get("seats") or {}).get(agent, "auto")
        if pin in ("deep", "reader"):
            return pin
        return "reader" if agent == "line_explainer" else "deep"

    def _pool_models(self) -> list[dict]:
        """All distinct live chat models across seats & pooled fleet GPUs."""
        seats = self._seat_models()
        seen: set[str] = set()
        out: list[dict] = []
        for m in (seats.get("deep"), seats.get("reader"), *self.hub.store.models.values()):
            if not m or m.get("kind") != "chat" or not m.get("base_url"):
                continue
            if m.get("status") == "starting":
                continue
            k = str(m.get("id") or m.get("base_url") or m.get("name"))
            if k not in seen:
                seen.add(k)
                out.append(m)
        return out

    def _active_concurrency(self, per_model: int, floor: int = 8) -> int:
        n = max(1, len(self._pool_models()))
        return max(floor, per_model * n)

    @staticmethod
    def _model_key(model: dict) -> str:
        return str(model.get("id") or model.get("name") or "model")

    def _sem(self, model: dict) -> asyncio.Semaphore:
        key = self._model_key(model)
        if key not in self.slots:
            self.slots[key] = asyncio.Semaphore(SLOTS_PER_MODEL)
        return self.slots[key]

    def _cond(self) -> asyncio.Condition:
        if self._bg_cond is None:
            self._bg_cond = asyncio.Condition()
        return self._bg_cond

    def _bg_limit(self) -> int:
        return BG_SLOTS_YIELD if self._interactive_active > 0 else BG_SLOTS_NORMAL

    async def _acquire_bg_slot(self, mkey: str) -> None:
        cond = self._cond()
        async with cond:
            await cond.wait_for(lambda: self._bg_in_flight.get(mkey, 0) < self._bg_limit())
            self._bg_in_flight[mkey] = self._bg_in_flight.get(mkey, 0) + 1

    async def _release_bg_slot(self, mkey: str) -> None:
        cond = self._cond()
        async with cond:
            self._bg_in_flight[mkey] = max(0, self._bg_in_flight.get(mkey, 1) - 1)
            cond.notify_all()

    async def _begin_interactive(self) -> None:
        cond = self._cond()
        async with cond:
            self._interactive_active += 1

    async def _end_interactive(self) -> None:
        cond = self._cond()
        async with cond:
            self._interactive_active = max(0, self._interactive_active - 1)
            cond.notify_all()

    @staticmethod
    def _seat_of(seats: dict, model: dict) -> str:
        """Which seat a model sits in ('deep' or 'reader'); both, when one model fills both seats, counts as deep."""
        return "deep" if model is seats.get("deep") else "reader"

    def _seat_label(self, art: dict, agent: str) -> str:
        seats = self._seat_models()
        home_seat = self._home_seat(art, agent)
        home = seats.get(home_seat)
        if not home:
            return "no model yet"
        other_seat = "reader" if home_seat == "deep" else "deep"
        other = seats[other_seat]
        two = other is not None and other is not home

        def plain(m: dict) -> str:   # "Qwen3.5 9B (4-bit) (deep)" -> "Qwen3.5 9B (4-bit)"
            return re.sub(r"\s*\((?:deep|reader)\)\s*$", "", m.get("name") or "model")

        name = plain(home)
        # the dual preset loads the same weights twice: then the seat is what tells the two apart
        same_name = two and plain(other) == name
        label = f"{name} · {home_seat}" if two else name
        if (art.get("seats") or {}).get(agent, "auto") == "auto" and two:
            return f"{label} + {other_seat if same_name else plain(other) + ' · ' + other_seat} (parallel)"
        return label

    async def _call(self, art: dict, agent: str, system: str, prompt: str, max_tokens: int, *,
                    borrow: bool = True, seat: str | None = None) -> dict | None:
        seats = self._seat_models()
        home_seat = seat or self._home_seat(art, agent)
        model = seats.get(home_seat)
        if model is None:
            return None
        pinned = (art.get("seats") or {}).get(agent, "auto") != "auto"
        if borrow and not pinned:
            # Least-loaded GPU selection across both seats + pooled fleet models (ties go to home_seat)
            other = seats["reader" if home_seat == "deep" else "deep"]
            cands = [model]
            if other is not None and other is not model and other.get("status") != "starting":
                cands.append(other)
            for extra in self._pool_models():
                if all(self._model_key(extra) != self._model_key(c) for c in cands):
                    cands.append(extra)
            if len(cands) > 1:
                model = min(cands, key=lambda m: self.in_flight.get(self._model_key(m), 0))
        mkey = self._model_key(model)
        interactive = agent in ("finder", "doubt", "idea_scribe")
        self.in_flight[mkey] = self.in_flight.get(mkey, 0) + 1
        try:
            if interactive:
                await self._begin_interactive()
                try:
                    return await self._llm_json(model, system, prompt, max_tokens=max_tokens, priority="high")
                finally:
                    await self._end_interactive()
            await self._acquire_bg_slot(mkey)
            try:
                ag = art["agents"].get(agent)
                if ag is not None:
                    used = ag.setdefault("used", {})
                    st = self._seat_of(seats, model)
                    used[st] = used.get(st, 0) + 1
                return await self._llm_json(model, system, prompt, max_tokens=max_tokens, priority="bg")
            finally:
                await self._release_bg_slot(mkey)
        finally:
            self.in_flight[mkey] = max(0, self.in_flight.get(mkey, 1) - 1)

    def _all_mock(self) -> bool:
        ms = list(self.hub.store.models.values())
        return bool(ms) and all(m.get("kind") == "mock" for m in ms)

    async def _wait_models(self, art: dict) -> None:
        if not any(m.get("kind") == "chat" for m in self.hub.store.models.values()):
            raise ApiError(409, "No model is loaded on this box. Load one from Crew, then press Resume.")
        deadline = time.time() + 1800
        while time.time() < deadline:
            m = _pick_model(self.hub, "deep")
            if m is not None and m.get("status") != "starting":
                return
            note = f"Waiting for {m.get('name') if m else 'a model'} to finish loading"
            if art.get("note") != note:
                art["note"] = note
                self._save(art)
            await asyncio.sleep(3)
        raise ApiError(504, "The model was still loading after 30 minutes.")

    # ---------------------------------------------------------------- LLM helper

    async def _llm_json(self, model: dict, system: str, prompt: str, max_tokens: int = 3200, *,
                        priority: str = "bg") -> dict | None:
        if self.hub.cfg.demo or not model or model.get("kind") == "mock":
            return None
        req_model = {**model, "extra_body": {**(model.get("extra_body") or {}), **NO_THINK}}
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        for attempt in range(2):
            try:
                text, _, _ = await stream_chat(self.hub.http, req_model, msgs, max_tokens=max_tokens,
                                               timeout_s=600, priority=priority)
                obj = _parse_json_obj(text)
                if obj is not None:
                    return obj
                log.warning("codex JSON parse miss (attempt %d), tail=%r", attempt + 1, (text or "")[-180:])
            except ChatError as e:
                log.warning("codex chat error (attempt %d): %s", attempt + 1, e)
                if attempt == 0:
                    await asyncio.sleep(3)
        return None

    # ---------------------------------------------------------------- Orchestrator

    async def _run_job(self, cid: str) -> None:
        art = self.jobs.get(cid)
        if not art:
            return
        try:
            art["status"] = "running"
            art["error"] = ""
            art["note"] = "Both agents running: Vyakhya (LOC) + Rachana (Multi-Pass Hierarchy)"
            demo = self.hub.cfg.demo or self._all_mock()
            if not demo:
                await self._wait_models(art)
                art["note"] = "Both agents running: Vyakhya (LOC) + Rachana (Multi-Pass Hierarchy)"
            seats = self._seat_models()
            m_reader, m_deep = seats["reader"], seats["deep"]
            art["agents"]["line_explainer"]["model"] = "demo-mock" if demo else self._seat_label(art, "line_explainer")
            art["agents"]["architect"]["model"] = "demo-mock" if demo else self._seat_label(art, "architect")
            self._save(art)

            doc_map = _build_codebase_map(art["doc"])

            # Run Agent 1 (Line Explainer) and Agent 2 (Multi-Pass Block/Multi-Block Architect) CONCURRENTLY!
            await asyncio.gather(
                self._run_agent1_lines(art, m_reader or m_deep, doc_map, demo),
                self._run_agent2_architect(art, m_deep or m_reader, doc_map, demo),
            )

            if cid in self.cancel_flags:
                return

            # Render standalone interactive HTML artifact off the event loop (skip raw source embedding above 150k LOC)
            total_loc = (art["doc"].get("stats") or {}).get("total_lines") or 0
            if total_loc <= 150_000:
                html = await asyncio.to_thread(render_html, art)
                await asyncio.to_thread(self._html_path(cid).write_text, html, "utf-8")
            art["status"] = "done"
            files = len((art["doc"].get("repo") or {}).get("files") or [])
            proven = sum(1 for r in art["relations"] if r.get("src") in ("code", "both"))
            art["note"] = (
                f"Complete: {len(art['line_explanations']):,} lines explained, "
                + (f"{files:,} files, " if files else "")
                + f"{len(art['blocks']):,} blocks, {len(art['multiblocks'])} systems, "
                f"{len(art['relations']):,} relations ({proven:,} seen in the code)."
            )
            await self._save_async(art, force=True)
            self._cloud_mirror(art)
        except asyncio.CancelledError:
            if art.get("status") == "running":
                art["status"] = "paused"
                art["note"] = "Paused."
                self._save(art)
                self._cloud_mirror(art)
            raise
        except ApiError as e:
            art["status"] = "failed"
            art["error"] = e.message if hasattr(e, "message") else str(e)
            art["note"] = art["error"][:240]
            self._save(art)
        except Exception as e:
            log.exception("codex job %s failed", cid)
            art["status"] = "failed"
            art["error"] = f"{type(e).__name__}: {e}"
            art["note"] = art["error"][:240]
            self._save(art)

    # ---------------------------------------------------------------- Agent 1: Line Explainer

    async def _run_agent1_lines(self, art: dict, model: dict | None, doc_map: str, demo: bool,
                                only: set[int] | None = None) -> None:
        ag = art["agents"]["line_explainer"]
        if only is None and ag.get("status") == "off":
            return
        ag["status"] = "running"
        ag["detail"] = "Scanning code cells..."
        await self._save_async(art, force=True)
        self._emit_run(art, "cx:vyakhya", "run.thinking", {"text": f"[{art['title']}] Starting parallel line-by-line walkthrough ({art['doc']['stats']['code_lines']:,} LOC)"})

        cells = art["doc"]["cells"]
        explained: dict = art["line_explanations"]
        conc = self._active_concurrency(10, floor=12)
        sem = asyncio.Semaphore(conc)

        # Build work chunks across all cells (instant fast-path for pure syntax delimiters; O(1) context slicing)
        chunks: list[tuple[dict, list[dict], list[dict], list[dict]]] = []
        for c in cells:
            if c.get("cell_type") == "markdown" or not c.get("lines"):
                continue
            if only is not None and c["index"] not in only:
                continue
            if only is None and c.get("explain") is False:
                continue
            all_lines = c["lines"]
            c_start = c.get("start_line") or (all_lines[0]["n"] if all_lines else 1)
            need_llm: list[dict] = []
            for ln in all_lines:
                txt = ln["text"]
                if not txt.strip():
                    continue
                key_n = str(ln["n"])
                if key_n in explained:
                    continue
                fast = _fast_trivial_line(txt)
                if fast is not None:
                    explained[key_n] = {"short": fast[0], "detail": fast[1], "role": fast[2]}
                else:
                    need_llm.append(ln)
            if not need_llm:
                continue
            for i in range(0, len(need_llm), LINE_CHUNK):
                batch = need_llm[i : i + LINE_CHUNK]
                first_idx = max(0, batch[0]["n"] - c_start)
                last_idx = min(len(all_lines) - 1, batch[-1]["n"] - c_start)
                ctx_before = all_lines[max(0, first_idx - 4) : first_idx]
                ctx_after = all_lines[last_idx + 1 : min(len(all_lines), last_idx + 4)]
                chunks.append((c, batch, ctx_before, ctx_after))

        if chunks:
            ag["done"] = len(explained)
            await self._save_async(art, force=False)

        async def do_chunk(c: dict, batch: list[dict], ctx_before: list[dict], ctx_after: list[dict]) -> None:
            if art["id"] in self.cancel_flags:
                return
            async with sem:
                if art["id"] in self.cancel_flags:
                    return
                off = c["start_line"] - 1 if art["doc"].get("source_type") == "repo" else 0   # repo: the file's own numbers
                span = f"L{batch[0]['n'] - off}–L{batch[-1]['n'] - off}"
                ag["detail"] = f"{c['label']} · {span}"
                await self._save_async(art, force=False)

                async def ask_lines(lines: list[dict]) -> dict[int, dict]:
                    prompt = LINE_PROMPT.format(
                        doc_map=doc_map,
                        cell_label=c["label"],
                        cell_title=c["title"],
                        cell_start=c["start_line"],
                        cell_end=c["end_line"],
                        lang=c.get("language") or "python",
                        output_snippet=(c.get("output") or "(no output)")[:800],
                        ctx_before="\n".join(f"L{x['n']}: {x['text']}" for x in ctx_before) or "(start)",
                        target_lines="\n".join(f"L{x['n']}: {x['text']}" for x in lines),
                        ctx_after="\n".join(f"L{x['n']}: {x['text']}" for x in ctx_after) or "(end)",
                        example_n=lines[0]["n"],
                    )
                    parsed = await self._call(art, "line_explainer", LINE_SYSTEM, prompt, min(3600, 120 * len(lines) + 320))
                    out: dict[int, dict] = {}
                    if isinstance(parsed, dict) and isinstance(parsed.get("lines"), list):
                        for item in parsed["lines"]:
                            if isinstance(item, list) and len(item) >= 2:
                                try:
                                    n = int(item[0])
                                except (TypeError, ValueError):
                                    continue
                                short_s = str(item[1] or "").strip()
                                detail = str(item[2] if len(item) > 2 else short_s).strip()
                                role = str(item[3] if len(item) > 3 else "compute").strip().lower()
                            elif isinstance(item, dict):
                                try:
                                    n = int(item.get("n"))
                                except (TypeError, ValueError):
                                    continue
                                detail = str(item.get("detail") or "").strip()
                                short_s = str(item.get("short") or "").strip()
                                role = str(item.get("role") or "compute").strip().lower()
                            else:
                                continue
                            if role not in ROLES:
                                role = "compute"
                            if detail or short_s:
                                out[n] = {"short": (short_s or detail[:60])[:110], "detail": (detail or short_s)[:700], "role": role}
                    return out

                got: dict[int, dict] = {}
                if demo:
                    await asyncio.sleep(0.02)
                else:
                    got = await ask_lines(batch)
                    # an answer cut short by the token limit keeps what it has; missed lines are asked once more
                    missed = [x for x in batch if x["n"] not in got and x["text"].strip()]
                    if len(missed) >= 3 and art["id"] not in self.cancel_flags:
                        got.update(await ask_lines(missed))

                # Fill every line in batch (LLM output, deterministic fallback only for rare missed lines)
                for ln in batch:
                    n = ln["n"]
                    if n in got:
                        explained[str(n)] = got[n]
                    else:
                        sh, det, rl = _heuristic_line_explain(ln["text"])
                        explained[str(n)] = {"short": sh, "detail": det, "role": rl}

                ag["done"] = len(explained)
                await self._save_async(art, force=False)
                self._emit_run(art, "cx:vyakhya", "run.text", {"text": f"Explained {c['label']} {span} ({len(explained):,}/{ag['total']:,} LOC)"})

        await asyncio.gather(*(do_chunk(*ch) for ch in chunks))
        if art["id"] in self.cancel_flags:
            return
        ag["done"] = len(explained)
        ag["status"] = "done"
        ag["detail"] = f"Explained all {len(explained):,} lines"
        await self._save_async(art, force=True)
        self._emit_run(art, "cx:vyakhya", "run.final", {"text": f"Completed line-by-line explanations for {art['title']} ({len(explained):,} LOC)."})

    # ---------------------------------------------------------------- Agent 2: Multi-Pass Block & Multi-Block Architect

    async def _run_agent2_architect(self, art: dict, model: dict | None, doc_map: str, demo: bool) -> None:
        ag = art["agents"]["architect"]
        if ag.get("status") == "off":
            return
        cells = [c for c in art["doc"]["cells"] if c.get("cell_type") != "markdown" and c.get("lines") and c.get("map") is not False]
        if not cells:
            ag["status"] = "off"
            ag["detail"] = "No code cells queued for mapping"
            await self._save_async(art, force=True)
            return
        total_lines = (art["doc"].get("stats") or {}).get("total_lines") or 0
        mega = (total_lines > MEGA_LINES or len(cells) > MEGA_FILES)

        # ---------- PASS 1: Parallel Dynamic Functional Bracketing (with Mega-Scale 1M-LOC tiering) ----------
        ag["status"] = "running"
        ag["pass"] = 1
        ag["total"] = len(cells)
        ag["done"] = len(art.get("pass1_done_cells") or [])
        ag["detail"] = (
            f"Pass 1/3 (Mega-Scale): indexing {len(cells):,} files ({total_lines:,} LOC)"
            if mega else "Pass 1/3 (Parallel): bracketing functional blocks across GPUs"
        )
        await self._save_async(art, force=True)

        done_cells = set(art.get("pass1_done_cells") or [])
        blocks: list[dict] = art["blocks"]
        todo = [c for c in cells if c["index"] not in done_cells]
        wsem = asyncio.Semaphore(self._active_concurrency(8, floor=10))

        # Precompute file import graph up front (fast O(N)) — used both for Mega-Scale hub ranking and Pass 2!
        flinks = art.get("file_links")
        if flinks is None:
            flinks = await asyncio.to_thread(file_links, art["doc"])
            art["file_links"] = flinks

        # Decide which cells get full deep LLM window bracketing vs instant structural AST + package LLM enrichment
        deep_indices: set[int] = set()
        if not mega:
            deep_indices = {c["index"] for c in todo}
        else:
            indeg: dict[str, int] = {}
            outdeg: dict[str, int] = {}
            for lk in flinks:
                outdeg[lk["from"]] = outdeg.get(lk["from"], 0) + 1
                indeg[lk["to"]] = indeg.get(lk["to"], 0) + 1
            scored_cells = []
            for c in todo:
                p = c.get("path") or c["label"]
                score = indeg.get(p, 0) * 3 + outdeg.get(p, 0) + (20 if c.get("explain") else 0) + min(5, len(c["lines"]) // 120)
                scored_cells.append((score, c["index"]))
            scored_cells.sort(reverse=True)
            deep_indices = {idx for _, idx in scored_cells[:MEGA_CORE_FILES]}
            for c in todo:
                if c.get("explain"):
                    deep_indices.add(c["index"])

        async def bracket_window(c: dict, seg: list[dict], outline_txt: str) -> list[dict]:
            if art["id"] in self.cancel_flags or not any(x["text"].strip() for x in seg):
                return []
            seg_start, seg_end = seg[0]["n"], seg[-1]["n"]
            async with wsem:
                if art["id"] in self.cancel_flags:
                    return []
                if demo:
                    await asyncio.sleep(0.015)
                    new_blocks, _ = self._demo_pass1(c, seg)
                    return new_blocks
                prompt = PASS1_PROMPT.format(
                    doc_map=doc_map,
                    cell_label=c["label"],
                    cell_title=c["title"],
                    file_outline=outline_txt,
                    seg_start=seg_start,
                    seg_end=seg_end,
                    cell_start=c["start_line"],
                    cell_end=c["end_line"],
                    numbered_code="\n".join(f"L{x['n']}: {x['text']}" for x in seg),
                    output_snippet=(c.get("output") or "(no output)")[:1000],
                )
                parsed = await self._call(art, "architect", PASS1_SYSTEM, prompt, 2200)
                new_blocks, _ = self._normalize_pass1(parsed, c, seg)
                return new_blocks

        async def bracket_cell_deep(c: dict) -> None:
            if art["id"] in self.cancel_flags:
                return
            outline_txt = _cell_outline_text(c)
            windows = _split_windows(c["lines"], c.get("language") or "", BLOCK_CHUNK)
            win_results = await asyncio.gather(*(bracket_window(c, seg, outline_txt) for seg in windows))
            if art["id"] in self.cancel_flags:
                return
            for new_blocks in win_results:
                for nb in new_blocks:
                    nb["id"] = f"B{len(blocks) + 1:02d}"
                    for sj, sb in enumerate(nb.get("sub_blocks") or [], start=1):
                        sb["id"] = f"{nb['id']}.{sj}"
                    blocks.append(nb)
            done_cells.add(c["index"])
            art["pass1_done_cells"] = sorted(done_cells)
            ag["done"] = len(done_cells)
            ag["detail"] = f"Pass 1/3: {len(done_cells):,}/{len(cells):,} files · {len(blocks):,} blocks"
            await self._save_async(art, force=False)

        # Mega-scale: instant static AST bracketing for non-core files (1M LOC in ~1-2s!)
        struct_cells = [c for c in todo if c["index"] not in deep_indices]
        if struct_cells:
            struct_blocks = await asyncio.to_thread(lambda: [b for c in struct_cells for b in _structural_blocks_for_cell(c)])
            blocks.extend(struct_blocks)
            for c in struct_cells:
                done_cells.add(c["index"])
            art["pass1_done_cells"] = sorted(done_cells)
            ag["done"] = len(done_cells)
            ag["detail"] = f"Pass 1/3 (Mega-Scale): indexed {len(struct_cells):,} files statically; deep-reading {len(deep_indices)} hubs"
            await self._save_async(art, force=True)

        deep_todo = [c for c in todo if c["index"] in deep_indices]
        if deep_todo:
            await asyncio.gather(*(bracket_cell_deep(c) for c in deep_todo))

        # Mega-scale package-level LLM enrichment for structurally-bracketed files (parallel batches of 18 files)
        if struct_cells and not demo and art["id"] not in self.cancel_flags:
            await self._enrich_structural_packages(art, blocks)

        if art["id"] in self.cancel_flags:
            return
        if not art.get("pass2_done"):
            # Concurrent windows hand out ids in arrival order; number them in reading order before anything cites them.
            blocks.sort(key=lambda b: (b["start_line"], b["end_line"]))
            for i, b in enumerate(blocks, start=1):
                b["id"] = f"B{i:02d}"
                b.pop("_structural", None)
                for sj, sb in enumerate(b.get("sub_blocks") or [], start=1):
                    sb["id"] = f"{b['id']}.{sj}"
            art["code_relations"] = await asyncio.to_thread(code_relations, art)
            await self._save_async(art, force=True)

        # ---------- PASS 2: Global Relational & Multi-Block Synthesis ----------
        if not art.get("pass2_done"):
            ag["pass"] = 2
            ag["detail"] = f"Pass 2/3 (Global): relating {len(blocks):,} blocks & building systems"
            await self._save_async(art, force=True)
            self._emit_run(art, "cx:rachana", "run.thinking", {"text": f"[Pass 2/3] Synthesizing global Multi-Blocks & cross-bracket relations across {len(blocks):,} blocks"})
            await self._run_pass2(art, model, demo)
            if art["id"] in self.cancel_flags:
                return
            art["pass2_done"] = True
            await self._save_async(art, force=True)
            self._cloud_mirror(art)
            self._emit_run(art, "cx:rachana", "run.text", {"text": f"[Pass 2/3] Built {len(art['multiblocks'])} Multi-Blocks & {len(art['relations']):,} cross-bracket relations"})

        # ---------- PASS 3: Selective Cross-Link Refinement (skips systems already enriched in Pass 2) ----------
        if not art.get("pass3_done"):
            ag["pass"] = 3
            ag["detail"] = f"Pass 3/3 (Refine): enriching {len(art['multiblocks'])} systems & back-links"
            await self._save_async(art, force=True)
            await self._run_pass3(art, model, demo)
            if art["id"] in self.cancel_flags:
                return
            art["pass3_done"] = True
            await self._save_async(art, force=True)

        # Relations the code proves join the model's; a pair both found is marked "both"
        if "code_relations" not in art:
            art["code_relations"] = await asyncio.to_thread(code_relations, art)
            art["file_links"] = await asyncio.to_thread(file_links, art["doc"])
        model_rels = [r for r in art["relations"] if r.get("src") != "code"]
        art["relations"] = merge_relations(model_rels, art["code_relations"])
        # Attach fast lookup indices (upstream / downstream) onto every block
        self._attach_backlinks(art)
        ag["status"] = "done"
        ag["detail"] = f"{len(art['blocks']):,} brackets · {len(art['multiblocks'])} systems · {len(art['relations']):,} links"
        await self._save_async(art, force=True)
        self._emit_run(art, "cx:rachana", "run.final", {"text": f"Completed 3-pass hierarchy for {art['title']}: {len(art['blocks']):,} brackets, {len(art['multiblocks'])} systems, {len(art['relations']):,} links."})

    async def _enrich_structural_packages(self, art: dict, blocks: list[dict]) -> None:
        """Batch-enrich structurally-indexed blocks by directory/package across all GPUs (scales cleanly to 1M LOC)."""
        struct_bs = [b for b in blocks if b.get("_structural")]
        if not struct_bs:
            return
        # Assign temporary stable IDs for this enrichment batch
        for idx, b in enumerate(struct_bs, start=1):
            b["_tid"] = f"S{idx}"
        by_pkg: dict[str, list[dict]] = {}
        for b in struct_bs:
            p = b["cell_label"].split(" · ")[0]
            pkg = p.rsplit("/", 1)[0] if "/" in p else "(root)"
            by_pkg.setdefault(pkg, []).append(b)
        sem = asyncio.Semaphore(self._active_concurrency(8, floor=8))

        async def enrich_batch(pkg: str, batch: list[dict]) -> None:
            if art["id"] in self.cancel_flags:
                return
            digest = "\n".join(
                f"{b['_tid']} ({b['cell_label']} L{b['start_line']}-{b['end_line']}): {b['title']} [defs: {', '.join(b.get('outputs') or []) or '-'}]"
                for b in batch
            )
            prompt = PACKAGE_PROMPT.format(title=art["title"], pkg=pkg, pkg_digest=digest[:12000])
            async with sem:
                parsed = await self._call(art, "architect", PACKAGE_SYSTEM, prompt, 1800)
            bm = (parsed or {}).get("blocks") if isinstance(parsed, dict) else None
            if not isinstance(bm, dict):
                return
            by_tid = {b["_tid"]: b for b in batch}
            for tid, info in bm.items():
                b = by_tid.get(tid)
                if not b or not isinstance(info, dict):
                    continue
                if info.get("title"):
                    b["title"] = str(info["title"])[:100]
                if info.get("core_purpose"):
                    b["core_purpose"] = str(info["core_purpose"])[:400]
                if info.get("how"):
                    b["how"] = str(info["how"])[:400]
                hue = str(info.get("hue") or "").lower()
                if hue in HUES:
                    b["hue"] = hue

        coros = []
        # Cap total package enrichment batches so even 1.5M LOC completes in a couple minutes
        for pkg, bl in sorted(by_pkg.items(), key=lambda kv: -len(kv[1]))[:80]:
            for i in range(0, min(len(bl), 72), 24):
                coros.append(enrich_batch(pkg, bl[i : i + 24]))
        if coros:
            await asyncio.gather(*coros)
        for b in struct_bs:
            b.pop("_tid", None)

    def _normalize_pass1(self, parsed: dict | None, cell: dict, seg: list[dict]) -> tuple[list[dict], str]:
        seg_start, seg_end = seg[0]["n"], seg[-1]["n"]
        raw_blocks = (parsed or {}).get("blocks") if isinstance(parsed, dict) else None
        out: list[dict] = []

        if isinstance(raw_blocks, list):
            for rb in raw_blocks:
                if not isinstance(rb, dict):
                    continue
                try:
                    sl = max(seg_start, min(seg_end, int(rb.get("start_line", seg_start))))
                    el = max(sl, min(seg_end, int(rb.get("end_line", sl))))
                except (TypeError, ValueError):
                    continue
                hue = str(rb.get("hue") or "").lower()
                if hue not in HUES:
                    hue = HUES[len(out) % len(HUES)]
                subs = []
                for sb in rb.get("sub_blocks") or []:
                    if not isinstance(sb, dict):
                        continue
                    try:
                        ssl = max(sl, min(el, int(sb.get("start_line", sl))))
                        sel = max(ssl, min(el, int(sb.get("end_line", ssl))))
                    except (TypeError, ValueError):
                        continue
                    if (ssl, sel) == (sl, el):
                        continue
                    subs.append({
                        "start_line": ssl,
                        "end_line": sel,
                        "title": str(sb.get("title") or "Sub-step")[:90],
                        "purpose": str(sb.get("purpose") or "")[:360],
                    })
                subs.sort(key=lambda x: (x["start_line"], x["end_line"]))
                out.append({
                    "cell_index": cell["index"],
                    "cell_label": cell["label"],
                    "start_line": sl,
                    "end_line": el,
                    "title": str(rb.get("title") or cell["title"] or f"{cell['label']} block")[:100],
                    "core_purpose": str(rb.get("core_purpose") or rb.get("purpose") or "Functional code block.")[:500],
                    "how": str(rb.get("how") or "")[:500],
                    "inputs": [str(x)[:80] for x in (rb.get("inputs") or [])[:6]],
                    "outputs": [str(x)[:80] for x in (rb.get("outputs") or [])[:6]],
                    "output_evidence": str(rb.get("output_evidence") or "")[:320],
                    "hue": hue,
                    "sub_blocks": subs,
                    "multiblock_id": "",
                    "codebase_role": "",
                    "upstream": [],
                    "downstream": [],
                })

        if not out:
            out.append({
                "cell_index": cell["index"],
                "cell_label": cell["label"],
                "start_line": seg_start,
                "end_line": seg_end,
                "title": cell["title"][:90] or f"{cell['label']} logic",
                "core_purpose": f"Implements the functional steps in {cell['label']} (L{seg_start}–L{seg_end}).",
                "how": "Executes sequential setup and operations within this segment.",
                "inputs": [],
                "outputs": [],
                "output_evidence": (cell.get("output") or "").splitlines()[0][:200] if cell.get("output") else "",
                "hue": HUES[cell["index"] % len(HUES)],
                "sub_blocks": [],
                "multiblock_id": "",
                "codebase_role": "",
                "upstream": [],
                "downstream": [],
            })

        out.sort(key=lambda x: (x["start_line"], x["end_line"]))
        # Prevent overlapping top-level brackets within the same segment
        clean: list[dict] = []
        for b in out:
            if clean and b["start_line"] <= clean[-1]["end_line"]:
                if b["end_line"] <= clean[-1]["end_line"]:
                    continue
                b["start_line"] = clean[-1]["end_line"] + 1
            if b["start_line"] <= b["end_line"]:
                clean.append(b)

        st_upd = str((parsed or {}).get("state_update") or "").strip()[:240]
        if not st_upd:
            st_upd = "; ".join(b["title"] for b in clean[:3])
        return clean, st_upd

    def _demo_pass1(self, cell: dict, seg: list[dict]) -> tuple[list[dict], str]:
        """Deterministic Pass-1 bracketing for --demo mode and unit tests."""
        seg_start, seg_end = seg[0]["n"], seg[-1]["n"]
        mid = (seg_start + seg_end) // 2
        if seg_end - seg_start >= 10:
            raw = [
                {
                    "start_line": seg_start, "end_line": mid,
                    "title": f"{cell['label']} setup & inputs",
                    "core_purpose": f"Initializes variables, imports, and configuration for {cell['title']}.",
                    "how": "Sets up environment state and parameters before execution.",
                    "inputs": ["runtime env"], "outputs": ["configured state"],
                    "output_evidence": "", "hue": HUES[cell["index"] % len(HUES)], "sub_blocks": [],
                },
                {
                    "start_line": mid + 1, "end_line": seg_end,
                    "title": f"{cell['label']} core execution",
                    "core_purpose": f"Runs the core logic and produces outputs for {cell['title']}.",
                    "how": "Executes the primary computation and logs observable results.",
                    "inputs": ["configured state"], "outputs": ["cell result"],
                    "output_evidence": (cell.get("output") or "").splitlines()[0][:140] if cell.get("output") else "",
                    "hue": HUES[(cell["index"] + 1) % len(HUES)], "sub_blocks": [],
                },
            ]
        else:
            raw = [{
                "start_line": seg_start, "end_line": seg_end,
                "title": cell["title"][:64] or f"{cell['label']} block",
                "core_purpose": f"Performs the self-contained functional step in {cell['label']}.",
                "how": "Runs directly with immediate output.",
                "inputs": [], "outputs": ["cell result"],
                "output_evidence": (cell.get("output") or "").splitlines()[0][:140] if cell.get("output") else "",
                "hue": HUES[cell["index"] % len(HUES)], "sub_blocks": [],
            }]
        return self._normalize_pass1({"blocks": raw, "state_update": cell["title"]}, cell, seg)

    async def _run_pass2(self, art: dict, model: dict | None, demo: bool) -> None:
        blocks = art["blocks"]
        if not blocks:
            return
        inv_lines = []
        for b in blocks:
            ins = ", ".join(b.get("inputs") or []) or "-"
            outs = ", ".join(b.get("outputs") or []) or "-"
            ev = f" | out: {b['output_evidence'][:90]}" if b.get("output_evidence") else ""
            inv_lines.append(
                f"{b['id']} ({b['cell_label']} {self._span(art, b)}): {b['title']} — "
                f"{b['core_purpose'][:160]} [in: {ins} -> out: {outs}]{ev}"
            )
        inventory = "\n".join(inv_lines)
        all_ids = [b["id"] for b in blocks]
        max_mb = max(2, min(10, (len(blocks) + 2) // 3))
        target_rels = max(3, min(10, len(blocks) // 3 + 2))

        big = not demo and (len(blocks) > BIG_PASS2_BLOCKS or len(inventory) > 18000)
        if demo:
            parsed = self._demo_pass2(art, blocks)
        elif big:
            parsed = await self._pass2_systems(art)
        else:
            code = art.get("code_relations") or []
            prompt = PASS2_PROMPT.format(
                doc_context=(art["doc"].get("doc_context") or art["title"])[:1600],
                n_blocks=len(blocks),
                n_cells=art["doc"]["stats"]["cells"],
                block_inventory=inventory[:24000],
                code_links="\n".join(f"{r['from']} -> {r['to']}: {r['why']}" for r in code[:90]) or "(none found)",
                all_block_ids=", ".join(all_ids),
                max_mb=max_mb,
                target_rels=target_rels,
                roles_rule=('For each block, include a 1-sentence "block_roles" entry (how it fits the wider codebase).'
                            if len(blocks) <= 12 else
                            'Leave "block_roles" empty ({}): Pass 3 writes them in parallel across GPUs. Keep the answer concise and fast.'),
            )
            parsed = await self._call(art, "architect", PASS2_SYSTEM, prompt, 3600, borrow=True)
        self._apply_pass2(art, parsed)
        if big and art["multiblocks"]:
            await self._pass2_relations(art)

    def _apply_pass2(self, art: dict, parsed: dict | None) -> None:
        blocks = art["blocks"]
        all_ids = [b["id"] for b in blocks]
        valid_bids = set(all_ids)
        assigned: set[str] = set()
        multiblocks: list[dict] = []

        if isinstance(parsed, dict) and isinstance(parsed.get("multiblocks"), list):
            for idx, mb in enumerate(parsed["multiblocks"], start=1):
                if not isinstance(mb, dict):
                    continue
                bids = [str(x) for x in (mb.get("block_ids") or []) if str(x) in valid_bids and str(x) not in assigned]
                if not bids:
                    continue
                assigned.update(bids)
                mid = f"MB{len(multiblocks) + 1:02d}"
                hue = str(mb.get("hue") or "").lower()
                if hue not in HUES:
                    hue = HUES[(idx - 1) % len(HUES)]
                rels = []
                for r in mb.get("relations") or []:
                    if isinstance(r, dict) and r.get("target"):
                        k = str(r.get("kind") or "feeds").lower()
                        rels.append({
                            "target": str(r["target"]),
                            "kind": k if k in REL_KINDS else "feeds",
                            "why": str(r.get("why") or "")[:240],
                        })
                multiblocks.append({
                    "id": mid,
                    "title": str(mb.get("title") or f"Stage {idx}")[:100],
                    "core_purpose": str(mb.get("core_purpose") or "")[:500],
                    "architecture_role": str(mb.get("architecture_role") or "")[:400],
                    "block_ids": bids,
                    "key_outcomes": str(mb.get("key_outcomes") or "")[:400],
                    "hue": hue,
                    "relations": rels,
                })

        # Ensure EVERY Pass-1 block belongs to a Multi-Block (zero orphans): O(N) lookup instead of O(N^2)!
        unassigned = [bid for bid in all_ids if bid not in assigned]
        if unassigned:
            if multiblocks:
                mb_of = {bid: mb for mb in multiblocks for bid in mb["block_ids"]}
                bmap = {b["id"]: b for b in blocks}
                by_cell_mb: dict[str, dict] = {}
                for mb in multiblocks:
                    for bid in mb["block_ids"]:
                        b0 = bmap.get(bid)
                        if b0:
                            by_cell_mb.setdefault(b0["cell_label"], mb)
                rank = {bid: i for i, bid in enumerate(all_ids)}
                last_mb = multiblocks[0]
                for bid in all_ids:
                    if bid in mb_of:
                        last_mb = mb_of[bid]
                        continue
                    b = bmap[bid]
                    target = by_cell_mb.get(b["cell_label"]) or last_mb
                    target["block_ids"].append(bid)
                    mb_of[bid] = target
                    by_cell_mb.setdefault(b["cell_label"], target)
                for mb in multiblocks:
                    mb["block_ids"].sort(key=lambda x: rank.get(x, 0))
            else:
                # Partition cleanly into ~3-5 block groups
                chunk_sz = max(2, (len(all_ids) + 3) // 4)
                for i in range(0, len(all_ids), chunk_sz):
                    grp = all_ids[i : i + chunk_sz]
                    mid = f"MB{len(multiblocks) + 1:02d}"
                    first_b = next(b for b in blocks if b["id"] == grp[0])
                    multiblocks.append({
                        "id": mid,
                        "title": f"Stage {len(multiblocks) + 1}: {first_b['title'][:50]}",
                        "core_purpose": f"Groups blocks {grp[0]}–{grp[-1]} spanning sequential pipeline steps.",
                        "architecture_role": "Forms a cohesive execution phase of the codebase.",
                        "block_ids": grp,
                        "key_outcomes": "",
                        "hue": HUES[len(multiblocks) % len(HUES)],
                        "relations": [],
                    })

        # Compute line/cell spans for each Multi-Block
        by_id = {b["id"]: b for b in blocks}
        for mb in multiblocks:
            childs = [by_id[bid] for bid in mb["block_ids"] if bid in by_id]
            mb["start_line"] = min(c["start_line"] for c in childs) if childs else 1
            mb["end_line"] = max(c["end_line"] for c in childs) if childs else 1
            cidxs = sorted({c["cell_index"] for c in childs})
            mb["cell_indices"] = cidxs
            for c in childs:
                c["multiblock_id"] = mb["id"]

        # Relations
        rels_out: list[dict] = []
        seen_rel: set[tuple[str, str, str]] = set()
        for r in (parsed.get("relations") or []) if isinstance(parsed, dict) else []:
            if not isinstance(r, dict):
                continue
            fr, to = str(r.get("from") or ""), str(r.get("to") or "")
            if fr not in valid_bids or to not in valid_bids or fr == to:
                continue
            k = str(r.get("kind") or "feeds").lower()
            if k not in REL_KINDS:
                k = "feeds"
            key = (fr, to, k)
            if key in seen_rel:
                continue
            seen_rel.add(key)
            rels_out.append({"from": fr, "to": to, "kind": k, "why": str(r.get("why") or "")[:280]})

        # Block roles from Pass 2
        if isinstance(parsed, dict) and isinstance(parsed.get("block_roles"), dict):
            for bid, role_txt in parsed["block_roles"].items():
                if bid in by_id and str(role_txt or "").strip():
                    by_id[bid]["codebase_role"] = str(role_txt).strip()[:400]

        # Architecture overview
        arch = (parsed.get("architecture") or {}) if isinstance(parsed, dict) else {}
        if not isinstance(arch, dict):
            arch = {}
        art["architecture"] = {
            "headline": str(arch.get("headline") or f"Hierarchical analysis of {art['title']}")[:240],
            "summary": str(arch.get("summary") or f"Organizes {len(blocks)} functional brackets across {len(multiblocks)} architectural multi-blocks.")[:1500],
            "layers": arch.get("layers") if isinstance(arch.get("layers"), list) else [],
        }
        art["multiblocks"] = multiblocks
        art["relations"] = rels_out

    async def _pass2_systems(self, art: dict) -> dict | None:
        """Large & 1M-LOC repositories: group files (or directories when >120 files) into systems."""
        blocks = art["blocks"]
        by_path: dict[str, list[dict]] = {}
        for b in blocks:
            by_path.setdefault(b["cell_label"].split(" · ")[0], []).append(b)
        by_pkg: dict[str, list[str]] = {}
        for p in by_path:
            pkg = p.rsplit("/", 1)[0] if "/" in p else "(root)"
            by_pkg.setdefault(pkg, []).append(p)
        use_pkgs = len(by_path) > 120
        digest, used = [], 0
        if use_pkgs:
            for pkg, paths in sorted(by_pkg.items(), key=lambda kv: -sum(len(by_path[p]) for p in kv[1])):
                bl_cnt = sum(len(by_path[p]) for p in paths)
                sample = "; ".join(f"{p.rsplit('/', 1)[-1]} ({by_path[p][0]['title'][:36]})" for p in paths[:5])
                line = f"{pkg}/ ({len(paths)} files, {bl_cnt} blocks): {sample}"[:320]
                if used + len(line) > 18000:
                    digest.append(f"... and {len(by_pkg) - len(digest)} more directories")
                    break
                digest.append(line)
                used += len(line)
        else:
            for path, bl in by_path.items():
                line = f"{path} ({bl[0]['id']}..{bl[-1]['id']}, {len(bl)} blocks): " + "; ".join(b["title"] for b in bl)
                line = line[:320]
                if used + len(line) > 18000:
                    digest.append(f"... and {len(by_path) - len(digest)} more files")
                    break
                digest.append(line)
                used += len(line)
        imports = "\n".join(f"{l['from']} -> {l['to']} ({', '.join(l['names'][:3])})" for l in (art.get("file_links") or [])[:90])
        prompt = SYSTEMS_PROMPT.format(
            doc_context=(art["doc"].get("doc_context") or art["title"])[:1600],
            n_files=len(by_path), n_blocks=len(blocks), file_digest="\n".join(digest),
            file_imports=imports or "(none found)", max_mb=min(12, max(3, (len(by_pkg) if use_pkgs else len(by_path)) // 3)),
        )
        parsed = await self._call(art, "architect", SYSTEMS_SYSTEM, prompt, 4096, borrow=True)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("multiblocks"), list):
            return parsed
        valid = {b["id"] for b in blocks}
        claimed = {str(x) for mb in parsed["multiblocks"] if isinstance(mb, dict) for x in (mb.get("block_ids") or []) if str(x) in valid}
        for mb in parsed["multiblocks"]:
            if not isinstance(mb, dict):
                continue
            ids = [str(x) for x in (mb.get("block_ids") or []) if str(x) in valid]
            for f in mb.get("files") or []:
                fkey = str(f).strip().rstrip("/")
                matched_paths = [fkey] if fkey in by_path else by_pkg.get(fkey, [])
                if not matched_paths and fkey:
                    matched_paths = [p for p in by_path if p == fkey or p.startswith(fkey + "/")]
                for mp in matched_paths:
                    for b in by_path.get(mp, []):
                        if b["id"] not in claimed:
                            ids.append(b["id"])
                            claimed.add(b["id"])
            mb["block_ids"] = ids
        parsed.setdefault("relations", [])
        return parsed

    async def _pass2_relations(self, art: dict) -> None:
        """Large repositories: relate each system's blocks to the rest, in parallel across all GPUs."""
        blocks = art["blocks"]
        by_id = {b["id"]: b for b in blocks}
        mb_of = {bid: mb["id"] for mb in art["multiblocks"] for bid in mb["block_ids"]}
        code = art.get("code_relations") or []
        seen = {(r["from"], r["to"], r["kind"]) for r in art["relations"]}
        sem = asyncio.Semaphore(self._active_concurrency(6, floor=6))

        async def one(mb: dict) -> None:
            own = [by_id[x] for x in mb["block_ids"] if x in by_id]
            ownset = {b["id"] for b in own}
            if not own or art["id"] in self.cancel_flags:
                return
            touching = [r for r in code if (r["from"] in ownset) != (r["to"] in ownset)]
            others: list[str] = []
            for r in touching:
                o = r["to"] if r["from"] in ownset else r["from"]
                if o not in others:
                    others.append(o)
            if len(others) < 12:
                for other in art["multiblocks"]:
                    if other is not mb:
                        others += [x for x in other["block_ids"][:2] if x not in others]
            prompt = SYSRELS_PROMPT.format(
                mb_id=mb["id"], mb_title=mb["title"], mb_purpose=mb.get("core_purpose") or "",
                own_blocks="\n".join(
                    f"{b['id']} ({b['cell_label']} {self._span(art, b)}): {b['title']} — {b['core_purpose'][:110]}"
                    f" [in: {', '.join(b.get('inputs') or []) or '-'} -> out: {', '.join(b.get('outputs') or []) or '-'}]"
                    for b in own[:70]),
                other_blocks="\n".join(f"{o} ({by_id[o]['cell_label']}, {mb_of.get(o, '?')}): {by_id[o]['title']}"
                                        for o in others[:60] if o in by_id) or "(none)",
                code_links="\n".join([f"{r['from']} -> {r['to']}: {r['why']}" for r in code
                                       if r["from"] in ownset or r["to"] in ownset][:50]) or "(none found)",
                n_rels=min(16, max(4, len(own))),
            )
            async with sem:
                parsed = await self._call(art, "architect", SYSRELS_SYSTEM, prompt, 2400)
            if not isinstance(parsed, dict):
                return
            for r in parsed.get("relations") or []:
                if not isinstance(r, dict):
                    continue
                fr, to = str(r.get("from") or ""), str(r.get("to") or "")
                if fr not in by_id or to not in by_id or fr == to or (fr not in ownset and to not in ownset):
                    continue
                k = str(r.get("kind") or "feeds").lower()
                k = k if k in REL_KINDS else "feeds"
                if (fr, to, k) in seen:
                    continue
                seen.add((fr, to, k))
                art["relations"].append({"from": fr, "to": to, "kind": k, "why": str(r.get("why") or "")[:280]})
            for bid, txt in (parsed.get("block_roles") or {}).items() if isinstance(parsed.get("block_roles"), dict) else []:
                if bid in ownset and str(txt or "").strip():
                    by_id[bid]["codebase_role"] = str(txt).strip()[:400]

        await asyncio.gather(*(one(mb) for mb in art["multiblocks"]))

    def _demo_pass2(self, art: dict, blocks: list[dict]) -> dict:
        mid_i = max(1, len(blocks) // 2)
        g1 = [b["id"] for b in blocks[:mid_i]]
        g2 = [b["id"] for b in blocks[mid_i:]]
        mbs = [{
            "id": "MB01", "title": "Foundation & Environment Pipeline",
            "core_purpose": "Prepares runtime resources, dependencies, and primary state.",
            "architecture_role": "Establishes the substrate consumed by downstream execution blocks.",
            "block_ids": g1, "key_outcomes": "Initialized environment and artifacts.", "hue": "sky",
            "relations": [{"target": "MB02", "kind": "feeds", "why": "passes initialized objects & paths"}] if g2 else [],
        }]
        if g2:
            mbs.append({
                "id": "MB02", "title": "Execution, Analysis & Verification",
                "core_purpose": "Runs the main workflow and verifies empirical outputs.",
                "architecture_role": "Produces the final observables grounded in cell outputs.",
                "block_ids": g2, "key_outcomes": "Verified execution results.", "hue": "mint", "relations": [],
            })
        rels = []
        for i in range(len(blocks) - 1):
            rels.append({
                "from": blocks[i]["id"], "to": blocks[i + 1]["id"],
                "kind": "feeds", "why": f"passes outputs from {blocks[i]['title']} into {blocks[i + 1]['title']}",
            })
        return {
            "architecture": {
                "headline": f"Two-stage modular pipeline for {art['title']}",
                "summary": f"Spans {len(blocks)} functional brackets organized into {len(mbs)} multi-blocks.",
                "layers": [{"id": "L1", "title": "End-to-End Pipeline", "multiblock_ids": [m["id"] for m in mbs]}],
            },
            "multiblocks": mbs,
            "relations": rels[:12],
            "block_roles": {b["id"]: f"Contributes `{b['title']}` within the overall pipeline." for b in blocks},
        }

    async def _run_pass3(self, art: dict, model: dict | None, demo: bool) -> None:
        """Pass 3: Revisit only Multi-Blocks whose child blocks still need global codebase_role enrichment."""
        blocks = art["blocks"]
        mbs = art["multiblocks"]
        if not blocks or not mbs or demo:
            return
        by_id = {b["id"]: b for b in blocks}
        # Skip Multi-Blocks whose blocks already got codebase_role from Pass 2 (avoids duplicate LLM pass!)
        need_mbs = []
        for mb in mbs:
            childs = [by_id[bid] for bid in mb["block_ids"] if bid in by_id]
            if not childs:
                continue
            have = sum(1 for b in childs if (b.get("codebase_role") or "").strip())
            if have < max(1, int(0.85 * len(childs))):
                need_mbs.append(mb)
        if not need_mbs:
            return
        valid_bids = set(by_id.keys())
        arch_sum = f"{(art.get('architecture') or {}).get('headline', '')} — {(art.get('architecture') or {}).get('summary', '')}"
        mb_list = "\n".join(f"- {m['id']} ({m['title']}): blocks {', '.join(m['block_ids'][:24])}" for m in mbs)
        seen_rel = {(r["from"], r["to"], r["kind"]) for r in art["relations"]}

        sem = asyncio.Semaphore(self._active_concurrency(6, floor=6))

        async def refine_mb(mb: dict) -> None:
            if art["id"] in self.cancel_flags:
                return
            async with sem:
                if art["id"] in self.cancel_flags:
                    return
                childs = [by_id[bid] for bid in mb["block_ids"] if bid in by_id]
                if not childs:
                    return
                child_txt = "\n".join(
                    f"  - {b['id']} ({b['cell_label']} {self._span(art, b)}): {b['title']} — {b['core_purpose'][:160]}"
                    for b in childs[:50]
                )
                mb_set = set(mb["block_ids"])
                touching = [
                    f"  - {r['from']} --[{r['kind']}]--> {r['to']}: {r['why']}"
                    for r in art["relations"]
                    if r["from"] in mb_set or r["to"] in mb_set
                ]
                prompt = PASS3_PROMPT.format(
                    arch_summary=arch_sum[:900],
                    mb_list=mb_list[:2000],
                    mb_id=mb["id"],
                    mb_title=mb["title"],
                    mb_purpose=mb["core_purpose"],
                    child_blocks=child_txt[:3500],
                    existing_rels="\n".join(touching[:20]) or "(none yet)",
                    valid_ids=", ".join(sorted(valid_bids)[:120]),
                )
                parsed = await self._call(art, "architect", PASS3_SYSTEM, prompt, 900)
                if not isinstance(parsed, dict):
                    return
                if isinstance(parsed.get("block_roles"), dict):
                    for bid, txt in parsed["block_roles"].items():
                        if bid in by_id and str(txt or "").strip():
                            by_id[bid]["codebase_role"] = str(txt).strip()[:450]
                for r in parsed.get("extra_relations") or []:
                    if not isinstance(r, dict):
                        continue
                    fr, to = str(r.get("from") or ""), str(r.get("to") or "")
                    if fr not in valid_bids or to not in valid_bids or fr == to:
                        continue
                    k = str(r.get("kind") or "feeds").lower()
                    if k not in REL_KINDS:
                        k = "feeds"
                    key = (fr, to, k)
                    if key in seen_rel:
                        continue
                    seen_rel.add(key)
                    art["relations"].append({"from": fr, "to": to, "kind": k, "why": str(r.get("why") or "")[:280]})

        await asyncio.gather(*(refine_mb(mb) for mb in need_mbs))

    # ---------------------------------------------------------------- Ask the map (AI search)

    async def find(self, cid: str, q: str) -> dict:
        """Which blocks answer a plain question ("which part controls the GPU?"). Words narrow, the model picks."""
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        q = " ".join((q or "").split())[:300]
        if not q:
            raise ApiError(400, "ask something, for example: which part controls the GPU?")
        blocks = art.get("blocks") or []
        if not blocks:
            raise ApiError(409, "the map is still being built; ask again when the first blocks appear")
        key = (cid, q.lower(), len(blocks), len(art.get("relations") or []))
        if key in self.find_cache:
            return self.find_cache[key]
        cells = {c["index"]: c for c in art["doc"]["cells"]}
        words = [w for w in re.findall(r"[a-z0-9_.]+", q.lower()) if len(w) >= 2 and w not in FIND_STOP]
        expanded = list(dict.fromkeys(words + [x for w in words for x in FIND_SYNONYMS.get(w.rstrip("s"), FIND_SYNONYMS.get(w, "")).split()]))

        # Cached O(1)-slice block index so "Ask the Map" stays <30ms even on 1,000,000-LOC codebases
        idx_key = (cid, len(blocks))
        cached_idx = self._find_index.get(idx_key)
        if cached_idx is None:
            meta_map: dict[str, str] = {}
            code_map: dict[str, str] = {}
            ident_map: dict[str, list[str]] = {}
            for b in blocks:
                c = cells.get(b["cell_index"])
                if c:
                    c_lines = c["lines"]
                    c_start = c.get("start_line") or (c_lines[0]["n"] if c_lines else 1)
                    lo_i = max(0, b["start_line"] - c_start)
                    hi_i = min(len(c_lines), b["end_line"] - c_start + 1)
                    code = "\n".join(ln["text"] for ln in c_lines[lo_i : min(hi_i, lo_i + 120)])
                else:
                    code = ""
                bid = b["id"]
                code_map[bid] = code.lower()
                meta_map[bid] = " ".join([
                    b["title"], b.get("core_purpose") or "", b.get("how") or "", b.get("codebase_role") or "",
                    " ".join(b.get("inputs") or []), " ".join(b.get("outputs") or []), b["cell_label"],
                ]).lower()
                idents: list[str] = []
                for tok in re.findall(r"[A-Za-z_][\w.]{3,}", code):
                    if tok not in idents and tok.lower() not in FIND_STOP:
                        idents.append(tok)
                    if len(idents) >= 10:
                        break
                ident_map[bid] = idents
            if len(self._find_index) > 12:
                self._find_index.clear()
            cached_idx = (meta_map, code_map, ident_map)
            self._find_index[idx_key] = cached_idx
        meta_map, code_map, ident_map = cached_idx

        scored = []
        for b in blocks:
            bid = b["id"]
            low = code_map.get(bid, "")
            meta = meta_map.get(bid, "")
            sc, hit = 0.0, []
            for w in expanded:
                weight = 1.0 if w in words else 0.55
                m, k = meta.count(w), low.count(w)
                if m or k:
                    hit.append(w)
                sc += weight * (2.0 * min(m, 3) + 0.6 * min(k, 6))
            scored.append((sc, b, hit, ident_map.get(bid, [])))
        scored.sort(key=lambda x: -x[0])
        positive = [x for x in scored if x[0] > 0]
        cands = positive[:50]
        if len(cands) < 14:
            cands += [x for x in scored if x[0] <= 0][: 80 - len(cands)]
        lines, used = [], 0
        for sc, b, hit, idents in cands:
            ln = (f"{b['id']} · {b['cell_label']} {self._span(art, b)} · {b['title']} — "
                  f"{(b.get('core_purpose') or '')[:100]} · {' '.join(idents[:8])}")[:280]
            if used + len(ln) > 14000:
                break
            lines.append(ln)
            used += len(ln)
        by_id = {b["id"]: b for b in blocks}
        out = {"q": q, "answer": "", "hits": [], "via": "words"}
        parsed = None
        if not (self.hub.cfg.demo or self._all_mock()):
            parsed = await self._call(art, "finder", FIND_SYSTEM,
                                      FIND_PROMPT.format(title=art["title"], question=q, candidates="\n".join(lines)), 700)
        if isinstance(parsed, dict) and isinstance(parsed.get("hits"), list):
            for h in parsed["hits"]:
                bid = str((h or {}).get("id") or "").strip() if isinstance(h, dict) else str(h)
                if bid in by_id and all(x["id"] != bid for x in out["hits"]):
                    out["hits"].append({"id": bid, "why": str(h.get("why") or "")[:240] if isinstance(h, dict) else ""})
            out["answer"] = str(parsed.get("answer") or "")[:500]
            out["via"] = "model"
        if not out["hits"]:
            for sc, b, hit, _ in positive[:6]:
                out["hits"].append({"id": b["id"], "why": "mentions " + ", ".join(hit[:4])})
            if out["via"] == "model" and not out["answer"]:
                out["answer"] = "The model found no clear match; these blocks share words with the question."
        for h in out["hits"]:
            b = by_id[h["id"]]
            h.update({"title": b["title"], "where": f"{b['cell_label']} {self._span(art, b)}",
                      "system": b.get("multiblock_id") or ""})
        if len(self.find_cache) > 200:
            self.find_cache.clear()
        self.find_cache[key] = out
        return out

    # ---------------------------------------------------------------- Agent Navigator & Floating Idea Assistant

    async def navigate(self, cid: str, q: str, *, current_file: str = "") -> dict:
        """Agent search & teleport: take the reader directly to the exact file, line, block, or sub-view."""
        art = self.get_or_pull(cid)
        q = " ".join((q or "").split())[:320]
        if not q:
            raise ApiError(400, "tell me where you want to go")
        low = q.lower()
        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        is_repo = doc.get("source_type") == "repo"
        blocks = art.get("blocks") or []

        # 1) Direct sub-view jump ("open see everything", "show relations", "go to overview", "open ideas")
        want_see = bool(re.search(r"\b(see\s*everything|constellation|graph|map\s+view)\b", low))
        if re.search(r"^\s*(?:go\s+to|open|show|take\s+me\s+to)?\s*(?:the\s+)?(overview|systems?)\s*$", low):
            return {"reply": "Opening Overview (systems).", "action": {"type": "switch_view", "sub_view": "overview"}, "hits": []}
        if re.search(r"^\s*(?:go\s+to|open|show|take\s+me\s+to)?\s*(?:the\s+)?(relations?|links?)\s*$", low):
            return {"reply": "Opening Relations.", "action": {"type": "switch_view", "sub_view": "relations"}, "hits": []}
        if re.search(r"^\s*(?:go\s+to|open|show|take\s+me\s+to)?\s*(?:the\s+)?(ideas?|notes?|marked\s+doc)\s*$", low):
            return {"reply": "Opening Ideas & Frontier Marked Doc.", "action": {"type": "switch_view", "sub_view": "ideas"}, "hits": []}
        if re.search(r"^\s*(?:go\s+to|open|show|take\s+me\s+to)?\s*(?:the\s+)?(see\s*everything|graph|map)\s*$", low):
            return {"reply": "Opening SeeEverything map.", "action": {"type": "switch_view", "sub_view": "see"}, "hits": []}

        # 2) Direct file + optional line match (e.g. "study.js line 140", "take me to sabha/codex.py:1140")
        line_m = re.search(r"(?:line\s+|#l|:l?|\bl)(\d{1,6})\b", low)
        wanted_line = int(line_m.group(1)) if line_m else None
        file_tokens = [t.strip("`'\",()[]") for t in re.findall(r"[a-zA-Z0-9_./-]+\.[a-zA-Z0-9]{1,8}", q)]
        if file_tokens or (wanted_line is not None and current_file):
            matched_cell = None
            if file_tokens:
                cand_paths = [(c, (c.get("path") or c.get("label") or "")) for c in cells]
                for tok in file_tokens:
                    tl = tok.lower()
                    matched_cell = next((c for c, p in cand_paths if p.lower() == tl), None)
                    if matched_cell is None:
                        matched_cell = next((c for c, p in cand_paths if p.lower().endswith("/" + tl) or p.lower().endswith(tl)), None)
                    if matched_cell is None:
                        matched_cell = next((c for c, p in cand_paths if tl in p.lower()), None)
                    if matched_cell is not None:
                        break
            elif current_file:
                matched_cell = next((c for c in cells if (c.get("path") or c.get("label")) == current_file), None)
            if matched_cell is not None:
                fp = matched_cell.get("path") or matched_cell.get("label") or ""
                off = (matched_cell["start_line"] - 1) if is_repo else 0
                local_line = wanted_line if wanted_line is not None else 1
                max_local = max(1, len(matched_cell.get("lines") or []))
                local_line = max(1, min(max_local, local_line))
                gline = local_line + off
                blk = next((b for b in blocks if b["start_line"] <= gline <= b["end_line"]), None)
                sub = "see" if (want_see and blk) else "code"
                return {
                    "reply": f"Taking you to `{fp}`" + (f" · L{local_line}" if wanted_line else "") + (f" ({blk['id']} {blk['title']})" if blk else "") + ".",
                    "action": {
                        "type": "jump_line" if wanted_line else "jump_file",
                        "sub_view": sub,
                        "file": fp,
                        "line": local_line,
                        "global_line": gline,
                        "block_id": blk["id"] if blk else "",
                    },
                    "hits": ([{
                        "block_id": blk["id"], "title": blk["title"], "file": fp, "line": local_line,
                        "global_line": gline, "why": blk.get("core_purpose") or "", "where": f"{fp} · L{local_line}",
                    }] if blk else []),
                }

        # 3) Semantic AI Agent search across all blocks + pinpoint best matching line inside the top block
        if not blocks:
            return {"reply": "Blocks are still being mapped — try naming a file directly (e.g. `codex.py`).", "action": None, "hits": []}
        res = await self.find(cid, q)
        by_id = {b["id"]: b for b in blocks}
        cells_by_idx = {c["index"]: c for c in cells}
        q_words = [w for w in re.findall(r"[a-z0-9_]+", low) if len(w) >= 3 and w not in FIND_STOP]

        def pinpoint(b: dict) -> tuple[str, int, int]:
            c = cells_by_idx.get(b["cell_index"])
            fp = (c.get("path") or c.get("label")) if c else b.get("cell_label", "").split(" · ")[0]
            off = (c["start_line"] - 1) if (c and is_repo) else 0
            best_g = b["start_line"]
            if c and q_words:
                best_sc = 0
                c_lines = c.get("lines") or []
                c_start = c.get("start_line") or 1
                lo_i = max(0, b["start_line"] - c_start)
                hi_i = min(len(c_lines), b["end_line"] - c_start + 1)
                for ln in c_lines[lo_i:hi_i]:
                    lt = ln["text"].lower()
                    sc = sum(1 for w in q_words if w in lt)
                    if sc > best_sc:
                        best_sc = sc
                        best_g = ln["n"]
            return fp, max(1, best_g - off), best_g

        nav_hits = []
        for h_item in (res.get("hits") or [])[:6]:
            b = by_id.get(h_item.get("id"))
            if not b:
                continue
            fp, loc_l, glob_l = pinpoint(b)
            nav_hits.append({
                "block_id": b["id"],
                "title": b.get("title") or h_item.get("title") or b["id"],
                "file": fp,
                "line": loc_l,
                "global_line": glob_l,
                "why": h_item.get("why") or b.get("core_purpose") or "",
                "where": f"{fp} · L{loc_l}",
            })
        if not nav_hits:
            return {
                "reply": res.get("answer") or "I couldn't find a matching spot in this codebase. Try naming a function, feature, or filename.",
                "action": None,
                "hits": [],
            }
        top = nav_hits[0]
        sub = "see" if want_see else "code"
        reply = res.get("answer") or f"Taking you to `{top['file']}` · L{top['line']} ({top['block_id']} {top['title']})."
        return {
            "reply": reply,
            "action": {
                "type": "jump_block",
                "sub_view": sub,
                "file": top["file"],
                "line": top["line"],
                "global_line": top["global_line"],
                "block_id": top["block_id"],
            },
            "hits": nav_hits,
        }

    async def idea_assist(self, cid: str, body: dict) -> dict:
        """Floating Idea Scribe: listens to spoken/typed thoughts, optionally cleans & classifies them with AI, and saves anchored to the codebase."""
        art = self.jobs.get(cid)
        if art is None:
            art = self.get_or_pull(cid)
            art = self.jobs[cid]
        raw = str(body.get("raw") or body.get("text") or "").strip()
        if not raw:
            raise ApiError(400, "say or type an idea first")
        polish = body.get("polish", True) is not False
        forced_kind = str(body.get("kind") or "").strip().lower()
        if forced_kind not in ("idea", "change", "bug", "question"):
            forced_kind = ""
        text_out = raw
        kind_out = forced_kind or "idea"

        if not forced_kind:
            rl = raw.lower()
            if any(k in rl for k in ("bug", "broken", "crash", "fix ", "doesn't work", "fails", "error")):
                kind_out = "bug"
            elif rl.endswith("?") or rl.startswith(("why ", "how ", "what ", "does ", "is ")):
                kind_out = "question"
            elif any(k in rl for k in ("change", "replace", "remove", "add ", "make it", "switch", "refactor", "move ", "update ")):
                kind_out = "change"

        demo = self.hub.cfg.demo or self._all_mock()
        ai_reply = ""
        if polish and not demo:
            seats = self._seat_models()
            model = seats.get("reader") or seats.get("deep")
            if model and model.get("status") != "starting":
                file_ctx = str(body.get("file") or "").strip()
                blk_ctx = str(body.get("block_id") or "").strip()
                sys_p = (
                    "You are Sabha's Idea Scribe, a tiny note-taking assistant helping a developer record ideas "
                    "while reading a codebase. Clean up spoken filler words and turn their note into a crisp, "
                    "faithful, actionable engineering note WITHOUT inventing requirements they did not mention. "
                    "Reply ONLY with JSON: {\"text\": \"...\", \"kind\": \"idea|change|bug|question\", \"reply\": \"short 8-14 word confirmation\"}."
                )
                usr_p = (
                    f"Codebase: {art.get('title') or ''}\n"
                    f"Location: {file_ctx or '(general)'} {blk_ctx}\n"
                    f"Developer said/wrote:\n{raw[:2000]}"
                )
                parsed = await self._call(art, "idea_scribe", sys_p, usr_p, 320, borrow=True, seat="reader")
                if isinstance(parsed, dict) and str(parsed.get("text") or "").strip():
                    text_out = str(parsed["text"]).strip()[:6000]
                    if not forced_kind and str(parsed.get("kind") or "").lower() in ("idea", "change", "bug", "question"):
                        kind_out = str(parsed["kind"]).lower()
                    ai_reply = str(parsed.get("reply") or "").strip()[:160]

        note = self.add_note(cid, {
            "scope": body.get("scope") or ("line" if body.get("global_line") or body.get("line_start") else "block" if body.get("block_id") else "file" if body.get("file") else "codebase"),
            "kind": kind_out,
            "file": body.get("file") or "",
            "line_start": body.get("line_start"),
            "line_end": body.get("line_end"),
            "global_line": body.get("global_line"),
            "block_id": body.get("block_id") or "",
            "text": text_out,
        })
        loc = note.get("file") or art.get("title") or "codebase"
        if note.get("line_start") is not None:
            loc += f" · L{note['line_start']}"
        reply = ai_reply or f"Saved [{kind_out.upper()}] on {loc}."
        return {"note": note, "assistant_reply": reply, "total_notes": len(art.get("notes") or [])}

    # ---------------------------------------------------------------- Fast Context-Aware AI Doubt Assistant

    def _build_doubt_context(self, art: dict, body: dict) -> tuple[str, str]:
        """Build a tight, high-signal context pack for the anchored cell/block/file/codebase so answers are sharp & fast."""
        doc = art.get("doc") or {}
        cells = doc.get("cells") or []
        cells_by_idx = {int(c["index"]): c for c in cells if "index" in c}
        blocks = art.get("blocks") or []
        blocks_by_id = {str(b["id"]): b for b in blocks if b.get("id")}
        mbs_by_id = {str(m["id"]): m for m in (art.get("multiblocks") or []) if m.get("id")}
        lex = art.get("line_explanations") or {}
        is_repo = doc.get("source_type") == "repo"

        scope = str(body.get("scope") or "").strip().lower()
        block_id = str(body.get("block_id") or "").strip()
        file_path = str(body.get("file") or "").strip()
        cell_index = body.get("cell_index")
        try:
            cell_index = int(cell_index) if cell_index is not None and cell_index != "" else None
        except (TypeError, ValueError):
            cell_index = None
        selection = str(body.get("selection") or "").strip()[:1600]

        blk = blocks_by_id.get(block_id) if block_id else None
        if blk is not None and cell_index is None:
            cell_index = int(blk["cell_index"]) if blk.get("cell_index") is not None else None
        cell = cells_by_idx.get(cell_index) if cell_index is not None else None
        if cell is None and file_path:
            cell = next((c for c in cells if (c.get("path") or c.get("label")) == file_path), None)

        parts: list[str] = [f"DOCUMENT / CODEBASE: {art.get('title') or art['id']}"]
        arch = art.get("architecture") or {}
        if scope == "codebase":
            if arch.get("headline") or arch.get("summary"):
                parts.append(f"OVERALL ARCHITECTURE: {arch.get('headline') or ''}\n{(arch.get('summary') or '')[:900]}")
        elif arch.get("headline"):
            parts.append(f"CODEBASE HEADLINE: {arch['headline'][:220]}")

        label_parts: list[str] = []
        if scope == "codebase":
            label_parts.append(art.get("title") or "Whole codebase")
        elif blk is not None:
            label_parts.append(f"{blk['id']} · {blk.get('title') or ''}")
        elif cell is not None:
            c_lbl = cell.get("label") or f"Cell {cell.get('index')}"
            c_ttl = cell.get("title") or ""
            label_parts.append(f"{c_lbl} — {c_ttl}".strip(" —"))
        elif file_path:
            label_parts.append(file_path)
        else:
            label_parts.append(art.get("title") or "Codebase")
        anchor_label = " · ".join(p for p in label_parts if p)[:140]

        # System / Multi-block context
        mb = mbs_by_id.get(str(blk.get("multiblock_id") or "")) if blk else None
        if mb is None and cell is not None:
            cell_blks = [b for b in blocks if b.get("cell_index") == cell.get("index")]
            if cell_blks and cell_blks[0].get("multiblock_id"):
                mb = mbs_by_id.get(str(cell_blks[0]["multiblock_id"]))
        if mb is not None and scope != "codebase":
            parts.append(
                f"SYSTEM ({mb['id']} {mb.get('title') or ''}): "
                f"{(mb.get('core_purpose') or '')[:350]}"
                + (f"\nRole: {mb['architecture_role'][:250]}" if mb.get("architecture_role") else "")
            )

        # Focused block details + upstream/downstream links
        if blk is not None and scope != "codebase":
            b_lines = [
                f"FOCUSED BLOCK: {blk['id']} — {blk.get('title') or ''} ({blk.get('cell_label') or ''} {self._span(art, blk)})",
            ]
            if blk.get("core_purpose"):
                b_lines.append(f"Purpose: {blk['core_purpose'][:500]}")
            if blk.get("codebase_role"):
                b_lines.append(f"Role in codebase: {blk['codebase_role'][:400]}")
            if blk.get("how"):
                b_lines.append(f"Mechanics: {blk['how'][:500]}")
            if blk.get("inputs"):
                b_lines.append("Inputs: " + ", ".join(str(x) for x in blk["inputs"][:10]))
            if blk.get("outputs"):
                b_lines.append("Outputs: " + ", ".join(str(x) for x in blk["outputs"][:10]))
            if blk.get("output_evidence"):
                b_lines.append(f"Observed output: {blk['output_evidence'][:320]}")
            up = [f"<- {r.get('kind', '')} from {r.get('id', '')} ({r.get('title', '')}): {str(r.get('why') or '')[:120]}" for r in (blk.get("upstream") or [])[:6]]
            dn = [f"-> {r.get('kind', '')} {r.get('id', '')} ({r.get('title', '')}): {str(r.get('why') or '')[:120]}" for r in (blk.get("downstream") or [])[:6]]
            if up:
                b_lines.append("Upstream links:\n  " + "\n  ".join(up))
            if dn:
                b_lines.append("Downstream links:\n  " + "\n  ".join(dn))
            parts.append("\n".join(b_lines))

        # Source code slice (block-focused or cell/file-focused)
        code_budget = 6800
        if scope != "codebase":
            target_cells: list[dict] = []
            if cell is not None:
                target_cells = [cell]
            elif file_path:
                target_cells = [c for c in cells if (c.get("path") or c.get("label")) == file_path][:3]
            if target_cells:
                c0 = target_cells[0]
                off = (c0["start_line"] - 1) if is_repo else 0
                c_lines = [ln for c in target_cells for ln in (c.get("lines") or [])]
                if blk is not None:
                    # Include block lines plus small surrounding context (12 lines before/after)
                    lo_n = max(1, int(blk["start_line"]) - 12)
                    hi_n = int(blk["end_line"]) + 12
                    picked = [ln for ln in c_lines if lo_n <= int(ln["n"]) <= hi_n]
                else:
                    picked = c_lines
                rendered: list[str] = []
                used_c = 0
                for ln in picked:
                    ln_num = int(ln["n"]) - off
                    line_s = f"L{ln_num}: {ln['text']}"
                    if used_c + len(line_s) + 1 > code_budget:
                        rendered.append(f"... ({len(picked) - len(rendered)} more lines omitted for speed)")
                        break
                    rendered.append(line_s)
                    used_c += len(line_s) + 1
                if rendered:
                    hdr = f"SOURCE CODE ({c0.get('label') or c0.get('path') or 'cell'} — {c0.get('title') or ''}):"
                    parts.append(hdr + "\n```" + (c0.get("lang") or "") + "\n" + "\n".join(rendered) + "\n```")
                # Include line explanations for picked lines if concise
                ex_items: list[str] = []
                ex_used = 0
                for ln in picked[:120]:
                    ex = lex.get(str(ln["n"]))
                    if not ex:
                        continue
                    s = f"L{int(ln['n']) - off}: {ex.get('short') or ''} — {ex.get('detail') or ''}".strip(" —")
                    if ex_used + len(s) > 2200:
                        break
                    ex_items.append(s)
                    ex_used += len(s)
                if ex_items:
                    parts.append("LINE EXPLANATIONS:\n" + "\n".join(ex_items))
                # Include blocks inside this cell when anchored to a cell (not a single block)
                if blk is None:
                    c_blks = [b for b in blocks if b.get("cell_index") == c0.get("index")]
                    if c_blks:
                        parts.append(
                            "BLOCKS IN THIS CELL:\n"
                            + "\n".join(f"- {b['id']} {b.get('title') or ''} ({self._span(art, b)}): {(b.get('core_purpose') or '')[:180]}" for b in c_blks[:18])
                        )
                # Cell execution output snippet
                out_txt = str(c0.get("output") or "").strip()
                if out_txt:
                    parts.append("CELL OUTPUT SNIPPET:\n" + out_txt[:1400])

        # Compact global map ONLY when user explicitly selects "Whole codebase" scope (keeps per-cell context laser-focused & fast!)
        if scope == "codebase":
            mbs = art.get("multiblocks") or []
            if mbs:
                parts.append(
                    "SYSTEMS:\n"
                    + "\n".join(f"- {m['id']} {m.get('title') or ''}: {(m.get('core_purpose') or '')[:220]}" for m in mbs[:24])
                )
            if blocks:
                parts.append(
                    "BLOCKS INDEX:\n"
                    + "\n".join(f"- {b['id']} ({b.get('cell_label') or ''}) {b.get('title') or ''}: {(b.get('core_purpose') or '')[:140]}" for b in blocks[:65])
                )

        # User's saved notes on this anchor (if any)
        notes = art.get("notes") or []
        rel_notes = [
            n for n in notes
            if (blk and n.get("block_id") == blk["id"])
            or (file_path and n.get("file") == file_path)
        ][:6]
        if rel_notes:
            parts.append("USER'S SAVED NOTES HERE:\n" + "\n".join(f"- [{(n.get('kind') or 'idea').upper()}] {str(n.get('text') or '')[:240]}" for n in rel_notes))

        if selection:
            parts.append(f"HIGHLIGHTED SNIPPET THE USER SELECTED:\n\"\"\"\n{selection}\n\"\"\"")

        return "\n\n".join(parts), anchor_label

    async def ask_doubt(self, cid: str, body: dict, *, on_piece=None) -> dict:
        """Fast, context-aware conversational doubt solver for any cell, block, file, or whole codebase."""
        art = self.jobs.get(cid)
        if art is None:
            art = self.get_or_pull(cid)
            art = self.jobs[cid]
        q = str(body.get("question") or body.get("q") or "").strip()
        if not q:
            raise ApiError(400, "ask a question first")
        deep_think = bool(body.get("think", False))
        history_in = body.get("history") if isinstance(body.get("history"), list) else []

        ctx_text, anchor_label = self._build_doubt_context(art, body)
        sys_prompt = (
            "You are Sabha's Doubt Solver — a sharp, warm, crystal-clear engineering & research tutor embedded "
            "right inside Code Codex.\n"
            "The user is reading code or a technical document and has a doubt about a concept, formula, line, "
            "design choice, or how pieces fit together.\n"
            "Rules:\n"
            "1. Answer the doubt DIRECTLY in the first 1-2 sentences with clear intuition, then give exact mechanics.\n"
            "2. Ground explanations in the provided code/context (cite line numbers like `L677` or block IDs like `B22` when relevant), "
            "and also explain underlying CS/ML/math concepts clearly from first principles when the user asks conceptual questions.\n"
            "3. Keep responses tight, scannable, and fast to read: short paragraphs, crisp bullet points, `$...$` / `$$...$$` for math, "
            "and tiny code snippets only when they clarify.\n"
            "4. Never invent behavior that contradicts the code shown. If something is outside the visible snippet, say so briefly and still explain the general concept."
        )

        msgs: list[dict] = [
            {
                "role": "system",
                "content": f"{sys_prompt}\n\n---\n\nACTIVE READING CONTEXT ({anchor_label}):\n\n{ctx_text}",
            },
        ]
        for turn in history_in[-6:]:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role")
            content = str(turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                msgs.append({"role": role, "content": content[:2200]})
        msgs.append({"role": "user", "content": q[:3000]})

        demo = self.hub.cfg.demo or self._all_mock()
        if demo:
            answer = (
                f"**Context:** `{anchor_label}`\n\n"
                f"*(Demo mode — no live GPU model loaded.)* You asked: _{q[:220]}_\n\n"
                "Once a GPU model (`deep` or `reader`) is ready, I'll stream full grounded explanations using the exact code, block links, and concepts here."
            )
            if on_piece:
                on_piece("text", answer)
            return {"answer": answer, "anchor": anchor_label, "model": "demo-mock"}

        seats = self._seat_models()
        cands = [m for m in (seats.get("reader"), seats.get("deep"), *self._pool_models()) if m and m.get("status") != "starting"]
        if not cands:
            raise ApiError(503, "No ready model yet — wait a moment for the GPU model to finish loading.")
        # Pick the least-loaded ready model for lowest latency
        model = min(cands, key=lambda m: self.in_flight.get(self._model_key(m), 0))
        extra = dict(model.get("extra_body") or {})
        if not deep_think:
            extra.update({"chat_template_kwargs": {"enable_thinking": False}, "temperature": 0.25})
        else:
            extra.setdefault("temperature", 0.35)
        req_model = {**model, "extra_body": extra}

        mkey = self._model_key(model)
        self.in_flight[mkey] = self.in_flight.get(mkey, 0) + 1
        await self._begin_interactive()
        try:
            text, thinking, usage = await stream_chat(
                self.hub.http,
                req_model,
                msgs,
                on_piece=on_piece,
                max_tokens=None,
                timeout_s=360,
                priority="high",
            )
        except ChatError as e:
            raise ApiError(502, f"Model error: {e}") from e
        finally:
            await self._end_interactive()
            self.in_flight[mkey] = max(0, self.in_flight.get(mkey, 1) - 1)

        clean_text = strip_think(text or "").strip() or (text or "").strip()
        return {
            "answer": clean_text,
            "thinking": (thinking or "").strip()[:12000],
            "anchor": anchor_label,
            "model": model.get("name") or model.get("served_name") or "model",
            "usage": usage,
        }

    # ---------------------------------------------------------------- explain more files, line by line, on demand

    def _explain_total(self, art: dict) -> int:
        return sum(1 for c in art["doc"]["cells"] if c.get("explain", True) for ln in c["lines"] if ln["text"].strip())

    def explain_cells(self, cid: str, cells: list) -> dict:
        art = self.jobs.get(cid)
        if art is None:
            raise ApiError(404, "no such codex job")
        idx = {c["index"]: c for c in art["doc"]["cells"]}
        want = set()
        for x in cells or []:
            try:
                ci = int(x)
                if ci in idx and idx[ci].get("cell_type") != "markdown" and idx[ci].get("lines"):
                    want.add(ci)
            except (TypeError, ValueError):
                continue
        if not want:
            raise ApiError(400, "name the files (cells) to explain")
        for i in want:
            idx[i]["explain"] = True
        ag = art["agents"]["line_explainer"]
        ag["total"] = self._explain_total(art)
        art["doc"]["stats"]["explain_lines"] = ag["total"]
        for f in (art["doc"].get("repo") or {}).get("files") or []:
            if any(i in want for i in f.get("cells") or []):
                f["mode"] = "lines"
        queue = set(art.get("explain_queue") or []) | want
        art["explain_queue"] = sorted(queue)
        ag["status"] = "running"
        ag["detail"] = f"Queued {len(want)} more file(s)"
        self._save(art)
        t = self.explain_tasks.get(cid)
        if t is None or t.done():
            t = asyncio.get_running_loop().create_task(self._explain_worker(cid))
            self.explain_tasks[cid] = t
            t.add_done_callback(lambda _: self.explain_tasks.pop(cid, None))
        return self._summary(art)

    async def _explain_worker(self, cid: str) -> None:
        art = self.jobs.get(cid)
        if not art:
            return
        demo = self.hub.cfg.demo or self._all_mock()
        doc_map = _build_codebase_map(art["doc"])
        try:
            while art.get("explain_queue") and cid not in self.cancel_flags:
                batch = set(art["explain_queue"])
                art["explain_queue"] = []
                await self._run_agent1_lines(art, None, doc_map, demo, only=batch)
            if art.get("status") == "done":
                self._html_path(cid).write_text(render_html(art), "utf-8")
                self._save(art)
        except Exception:
            log.exception("codex explain worker %s failed", cid)

    def _attach_backlinks(self, art: dict) -> None:
        by_id = {b["id"]: b for b in art.get("blocks") or []}
        for b in by_id.values():
            b["upstream"] = []
            b["downstream"] = []
        for r in art.get("relations") or []:
            fr, to = by_id.get(r["from"]), by_id.get(r["to"])
            if fr and to:
                fr["downstream"].append({"id": to["id"], "title": to["title"], "cell": to["cell_label"], "kind": r["kind"], "why": r["why"]})
                to["upstream"].append({"id": fr["id"], "title": fr["title"], "cell": fr["cell_label"], "kind": r["kind"], "why": r["why"]})


# ---------------------------------------------------------------- REST routes


def add_routes(router, hub_of, body_of) -> None:
    def cx(request) -> CodexManager:
        return hub_of(request).codex

    async def codex_list(request):
        mgr = cx(request)
        if (mgr._remote_ts == 0 or (not mgr._remote and time.time() - mgr._remote_ts > 20)) and mgr._sync_token() and not mgr.hub.cfg.demo:
            await asyncio.to_thread(mgr.refresh_cloud, False)
        return web.json_response(mgr.list())

    async def codex_upload(request):
        """Accept either raw file body (?name=report.pdf) or multipart/form-data."""
        ctype = (request.headers.get("Content-Type") or "").lower()
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            field = await reader.next()
            if field is None:
                raise ApiError(400, "no file in multipart upload")
            name = field.filename or request.query.get("name") or "upload.pdf"
            chunks = []
            total = 0
            while True:
                chunk = await field.read_chunk(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise ApiError(413, f"file too large (max {MAX_UPLOAD_BYTES // 2**20} MB)")
                chunks.append(chunk)
            data = b"".join(chunks)
        else:
            name = request.query.get("name") or "upload.pdf"
            data = await request.read()
        out = await asyncio.to_thread(cx(request).save_upload, name, data)
        return web.json_response(out, status=201)

    async def codex_create(request):
        b = await body_of(request)
        mgr = cx(request)
        if b.get("repo"):
            out = await mgr.create_repo(b)
        else:
            out = await asyncio.to_thread(mgr.create, b, start=False)
        if out.get("status") != "done":
            mgr._launch(out["id"])
        return web.json_response(out, status=201)

    async def repo_scan(request):
        b = await body_of(request)
        return web.json_response(await cx(request).repos.scan(str(b.get("url") or "")))

    async def codex_remap(request):
        return web.json_response(cx(request).remap(request.match_info["id"]))

    async def codex_find(request):
        b = await body_of(request)
        return web.json_response(await cx(request).find(request.match_info["id"], str(b.get("q") or "")))

    async def codex_navigate(request):
        b = await body_of(request)
        return web.json_response(await cx(request).navigate(
            request.match_info["id"],
            str(b.get("q") or ""),
            current_file=str(b.get("current_file") or ""),
        ))

    async def codex_idea_assist(request):
        b = await body_of(request)
        return web.json_response(await cx(request).idea_assist(request.match_info["id"], b), status=201)

    async def codex_ask(request):
        b = await body_of(request)
        cid = request.match_info["id"]
        mgr = cx(request)
        if b.get("stream", True) is False:
            return web.json_response(await mgr.ask_doubt(cid, b))

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)

        loop = asyncio.get_running_loop()
        q_ev: asyncio.Queue = asyncio.Queue()

        def on_piece(kind: str, piece: str) -> None:
            loop.call_soon_threadsafe(q_ev.put_nowait, (kind, piece))

        async def run_ask() -> None:
            try:
                res = await mgr.ask_doubt(cid, b, on_piece=on_piece)
                await q_ev.put(("done", res))
            except ApiError as e:
                await q_ev.put(("error", {"error": e.message, "status": e.status}))
            except Exception as e:
                log.exception("codex_ask failed")
                await q_ev.put(("error", {"error": str(e) or "Could not answer right now"}))

        task = asyncio.create_task(run_ask())
        try:
            while True:
                kind, payload = await q_ev.get()
                if kind in ("text", "thinking"):
                    chunk = json.dumps({"type": kind, "delta": payload}, ensure_ascii=False)
                    await resp.write(f"data: {chunk}\n\n".encode("utf-8"))
                elif kind == "done":
                    chunk = json.dumps({"type": "done", **payload}, ensure_ascii=False)
                    await resp.write(f"data: {chunk}\n\n".encode("utf-8"))
                    break
                elif kind == "error":
                    chunk = json.dumps({"type": "error", **payload}, ensure_ascii=False)
                    await resp.write(f"data: {chunk}\n\n".encode("utf-8"))
                    break
        except (asyncio.CancelledError, ConnectionResetError):
            task.cancel()
        finally:
            if not task.done():
                task.cancel()
        try:
            await resp.write_eof()
        except Exception:
            pass
        return resp

    async def codex_explain(request):
        b = await body_of(request)
        return web.json_response(cx(request).explain_cells(request.match_info["id"], b.get("cells") or []))

    async def codex_get(request):
        mgr = cx(request)
        art = await mgr.ensure_hydrated(request.match_info["id"])
        if request.query.get("slim") == "1":
            fp = request.query.get("file") or ""
            payload = await asyncio.to_thread(mgr.slim_view, art, fp)
            return web.json_response(payload)
        return web.json_response(art)

    async def codex_cells(request):
        mgr = cx(request)
        art = await mgr.ensure_hydrated(request.match_info["id"])
        fp = request.query.get("path") or ""
        raw_idx = request.query.get("indices") or ""
        idxs = [int(x) for x in raw_idx.split(",") if x.strip().isdigit()] if raw_idx else None
        payload = await asyncio.to_thread(mgr.get_cells_slice, art, file_path=fp, indices=idxs)
        return web.json_response(payload)

    async def codex_pull(request):
        return web.json_response(await asyncio.to_thread(cx(request).pull_from_cloud, request.match_info["id"]))

    async def codex_sync(request):
        st = await asyncio.to_thread(cx(request).refresh_cloud, True)
        return web.json_response({"cloud": st, **cx(request).list()})

    async def archive_get(request):
        mgr = cx(request)
        hub = hub_of(request)
        if mgr._sync_token() and not mgr.hub.cfg.demo:
            if mgr._remote_ts == 0:
                await asyncio.to_thread(mgr.refresh_cloud, False)
            if getattr(hub.study, "_remote_ts", 0) == 0:
                try:
                    await asyncio.to_thread(hub.study.refresh_cloud, False)
                except Exception:
                    pass
            if getattr(hub.web_research, "_remote_ts", 0) == 0:
                try:
                    await asyncio.to_thread(hub.web_research.refresh_cloud, False)
                except Exception:
                    pass
        return web.json_response(await asyncio.to_thread(mgr.archive_overview))

    async def archive_sync(request):
        await asyncio.to_thread(cx(request).refresh_cloud, True)
        try:
            await asyncio.to_thread(hub_of(request).study.refresh_cloud, True)
        except Exception:
            pass
        try:
            await asyncio.to_thread(hub_of(request).web_research.refresh_cloud, True)
        except Exception:
            pass
        return web.json_response(await asyncio.to_thread(cx(request).archive_overview))

    async def codex_stop(request):
        return web.json_response(cx(request).stop(request.match_info["id"]))

    async def codex_resume(request):
        return web.json_response(cx(request).resume(request.match_info["id"]))

    async def codex_delete(request):
        await cx(request).delete(request.match_info["id"])
        return web.json_response({"ok": True})

    async def codex_update(request):
        b = await body_of(request)
        title = str((b or {}).get("title") or "").strip()
        return web.json_response(await asyncio.to_thread(cx(request).rename, request.match_info["id"], title))

    async def codex_clear_explanations(request):
        b = await body_of(request) if request.can_read_body else {}
        return web.json_response(cx(request).clear_explanations(request.match_info["id"], (b or {}).get("cells")))

    async def codex_notes_list(request):
        return web.json_response(await asyncio.to_thread(cx(request).list_notes, request.match_info["id"]))

    async def codex_notes_add(request):
        b = await body_of(request)
        return web.json_response(await asyncio.to_thread(cx(request).add_note, request.match_info["id"], b), status=201)

    async def codex_notes_update(request):
        b = await body_of(request)
        return web.json_response(cx(request).update_note(request.match_info["id"], request.match_info["nid"], b))

    async def codex_notes_delete(request):
        cx(request).delete_note(request.match_info["id"], request.match_info["nid"])
        return web.json_response({"ok": True})

    async def codex_seen(request):
        b = await body_of(request)
        return web.json_response(await asyncio.to_thread(cx(request).set_seen, request.match_info["id"], b or {}))

    async def codex_mark(request):
        b = await body_of(request)
        return web.json_response(await asyncio.to_thread(cx(request).toggle_mark, request.match_info["id"], b or {}))

    async def codex_ideas_md(request):
        mgr = cx(request)
        art = await asyncio.to_thread(mgr.get_or_pull, request.match_info["id"])
        md = mgr.render_ideas_markdown(art)
        safe_title = re.sub(r"[^A-Za-z0-9._\-]+", "_", art.get("title") or art["id"]).strip("_") or art["id"]
        headers = {"Cache-Control": "no-cache"}
        if request.query.get("download") == "1":
            headers["Content-Disposition"] = f'attachment; filename="{safe_title}-ideas.md"'
        return web.Response(text=md, content_type="text/markdown", charset="utf-8", headers=headers)

    async def codex_html(request):
        mgr = cx(request)
        cid = request.match_info["id"]
        art = await mgr.ensure_hydrated(cid)
        p = mgr._html_path(cid)
        # Always re-render fresh if still running or missing so partial artifacts are exportable anytime!
        html = render_html(art)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(html, "utf-8")
        safe_title = re.sub(r"[^A-Za-z0-9._\-]+", "_", art.get("title") or cid).strip("_") or cid
        dl = request.query.get("download") == "1"
        headers = {"Cache-Control": "no-cache"}
        if dl:
            headers["Content-Disposition"] = f'attachment; filename="{safe_title}-codex.html"'
        return web.Response(text=html, content_type="text/html", charset="utf-8", headers=headers)

    async def codex_json(request):
        art = await cx(request).ensure_hydrated(request.match_info["id"])
        safe_title = re.sub(r"[^A-Za-z0-9._\-]+", "_", art.get("title") or art["id"]).strip("_") or art["id"]
        return web.Response(
            text=json.dumps(art, indent=2, ensure_ascii=False),
            content_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{safe_title}-codex.json"'},
        )

    async def codex_sabha(request):
        art = await cx(request).ensure_hydrated(request.match_info["id"])
        data = await asyncio.to_thread(build_codex_bundle, art)
        fname = safe_bundle_filename(art.get("title") or art["id"], art["id"])
        return web.Response(
            body=data,
            content_type=MIME_SABHA,
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-cache",
            },
        )

    router.add_get("/api/codex", codex_list)
    router.add_post("/api/codex/upload", codex_upload)
    router.add_post("/api/codex/sync", codex_sync)
    router.add_post("/api/codex/repo/scan", repo_scan)
    router.add_post("/api/codex", codex_create)
    router.add_get("/api/codex/{id}", codex_get)
    router.add_get("/api/codex/{id}/cells", codex_cells)
    router.add_post("/api/codex/{id}/pull", codex_pull)
    router.add_post("/api/codex/{id}/stop", codex_stop)
    router.add_post("/api/codex/{id}/resume", codex_resume)
    router.add_post("/api/codex/{id}/find", codex_find)
    router.add_post("/api/codex/{id}/navigate", codex_navigate)
    router.add_post("/api/codex/{id}/idea-assist", codex_idea_assist)
    router.add_post("/api/codex/{id}/ask", codex_ask)
    router.add_post("/api/codex/{id}/remap", codex_remap)
    router.add_post("/api/codex/{id}/explain", codex_explain)
    router.add_post("/api/codex/{id}/explanations/clear", codex_clear_explanations)
    router.add_delete("/api/codex/{id}/explanations", codex_clear_explanations)
    router.add_get("/api/codex/{id}/notes", codex_notes_list)
    router.add_post("/api/codex/{id}/notes", codex_notes_add)
    router.add_patch("/api/codex/{id}/notes/{nid}", codex_notes_update)
    router.add_delete("/api/codex/{id}/notes/{nid}", codex_notes_delete)
    router.add_post("/api/codex/{id}/seen", codex_seen)
    router.add_post("/api/codex/{id}/mark", codex_mark)
    router.add_get("/api/codex/{id}/ideas.md", codex_ideas_md)
    router.add_patch("/api/codex/{id}", codex_update)
    router.add_delete("/api/codex/{id}", codex_delete)
    router.add_get("/api/codex/{id}/artifact.html", codex_html)
    router.add_get("/api/codex/{id}/artifact.json", codex_json)
    router.add_get("/api/codex/{id}/export.sabha", codex_sabha)
    router.add_get("/api/archive", archive_get)
    router.add_post("/api/archive/sync", archive_sync)
