"""Study: four guides read one paper with you (PROTOCOL.md section 32).

  Atlas    the overview. Reads the whole paper, writes the big picture and a tour of what matters.
  Vernier  the numbers. Finds the results and measurements and shows why they make the paper strong.
  Lantern  paragraph by paragraph. Explains each paragraph when you step to it (Next, Next, Next).
  Horizon  what comes next. New ideas, workarounds for the limits, newer related papers from arXiv.

  GET    /api/studies                       the studies, newest first (no paper text)
  POST   /api/studies                       {source?, text?, question?, guides?: [names]} -> the study
  GET    /api/studies/{id}                  one study with every guide's state and tour
  GET    /api/studies/{id}/paper            the paper as paragraphs [{i, sec, kind, text}] and sections [{title, first}]
  POST   /api/studies/{id}/explain          {i} -> {i, text}: Lantern on paragraph i (cached; the next two are prepared)
  POST   /api/studies/{id}/ask              {guide, question, i?, stop?} -> {answer}
  POST   /api/studies/{id}/guides/{g}/run   run one guide (again)
  POST   /api/studies/{id}/stop             stop every guide that is still working
  DELETE /api/studies/{id}

A tour is a list of stops {kind, title, say, at?: {i, s, e}, ...}. `at` points into the paper: paragraph i,
characters s to e, so the app can highlight the exact sentence. Quotes the models copy are found in the paper
here (exact first, then by word overlap); a number Vernier reports that does not appear in the paper is dropped.
Every model call is one plain chat completion, recorded for Conversations (exchanges scope "study").
Files: <data>/studies/<id>/{study.json, paper.json, explains.json}.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import random
import re
import shutil
import time
from pathlib import Path

from aiohttp import web

from . import exchanges, study_docs, study_export, webtools
from .bundle import MIME_SABHA, build_study_bundle, safe_bundle_filename
from .codex import _parse_json_obj, _pick_model
from .talk import ChatError, stream_chat, strip_think
from .util import ApiError, atomic_write_bytes, atomic_write_json, inside, new_id, now, short

log = logging.getLogger("sabha.study")

GUIDES = ("atlas", "vernier", "lantern", "horizon")
NAMES = {"atlas": "Atlas", "vernier": "Vernier", "lantern": "Lantern", "horizon": "Horizon"}
ROLES = {"atlas": "the overview guide", "vernier": "the numbers guide", "lantern": "the paragraph guide",
         "horizon": "the what-next guide"}
SEAT = {"atlas": "deep", "vernier": "reader", "lantern": "reader", "horizon": "deep"}  # which model serves which guide
WORK = ("atlas", "vernier", "horizon")  # guides that read ahead; Lantern works on demand
PAPER_CHARS = 46000      # how much of the paper Atlas and Horizon see at once (about 12k tokens)
CHUNK_CHARS = 7000       # Vernier reads the paper in parts this big
MAX_PARAS = 420

BASE_RULES = ("You are {name}, {role} in Sabha's study room, where a learner reads a research paper with four "
              "guides. Use plain words and short sentences. Be honest and specific. Never invent anything "
              "that is not in the paper.")

ATLAS_TASK = """Read the paper above and show a learner what matters in it. Answer with ONE JSON object only:
{"one_line": "the paper in one sentence a student understands",
 "summary": "4 to 6 sentences: the problem, the idea, how they test it, what they found",
 "stops": [{"title": "3 to 7 word heading", "quote": "one sentence copied EXACTLY from the paper", "say": "2 or 3 sentences: what this means and why it matters"}],
 "takeaways": ["3 short lines a learner should remember"],
 "questions": ["2 questions a curious reader might ask next"]}
Give 6 to 8 stops, in the order they appear in the paper: the problem, the key idea, how it works, the main result, a limit. Every quote must be copied word for word from the paper text."""

VERNIER_PART = """From this part of the paper, list the numbers that show what the paper achieved or measured:
accuracy, error, speed, cost, memory, size, scores, gains over a baseline. Skip plain settings (learning rate,
batch size, number of layers, dates) unless they are the point. Answer with ONE JSON object only:
{"values": [{"value": "the number with its unit, as written", "what": "what was measured, on what", "compare": "what it is compared with, or empty", "quote": "the sentence that contains the number, copied exactly"}]}
At most 8 values. Use only this text. If it has no such numbers, answer {"values": []}."""

VERNIER_PICK = """Above are measured values found in the paper, numbered. Pick the 5 to 8 that best show why this paper
matters, ordered as a story with the headline result first. Answer with ONE JSON object only:
{"headline": "one or two sentences: what the numbers say about this paper, strong or weak",
 "stops": [{"n": the value's number, "title": "3 to 6 words that name exactly what this value measures (same task, same dataset as its line)", "why": "2 sentences: what this number shows and why it is impressive, or what it means if it is modest"}],
 "caveat": "one sentence on something important the numbers do not show: a test that is missing, a cost, a setting not covered"}"""

LANTERN_TASK = """Explain the paragraph above to a smart learner who is new to this field. Use this markdown shape:
**In plain words** 2 to 4 sentences.
**Why it is here** one sentence on what this paragraph does for the paper.
**Terms** up to 3 bullets **term**: meaning, only for jargon a newcomer would not know. Leave out if none.
Under 200 words. Refer to "the authors" or "the paper" (never "your method"). Write any inline math tightly like $x_t$ (NO spaces right inside $...$, NEVER inside backticks). Do not repeat the paragraph."""

LANTERN_MATH_PARA_TASK = """Explain the paragraph above to a smart learner who is new to this field. Use this exact markdown shape:
**In plain words** 2 to 3 crisp sentences explaining the core idea in plain language.
**Why it is here** one sentence on what this paragraph does for the paper.
**Math & symbols** bullet list breaking down EACH key symbol/term that ACTUALLY appears in this paragraph (no duplicates, never invent symbols not in the paragraph), formatted like - $x_t$: meaning.
**Terms** up to 2 bullets **term**: meaning, only for jargon a newcomer would not know. Leave out if none.
#### How a researcher arrived here
A numbered list (3 to 4 crisp steps, no blank lines between items) tracing the real intellectual path the authors took to arrive at this idea or formula. Give each step a SPECIFIC, concrete bold title (NOT generic labels like "The bottleneck"):
1. **<Specific prior failure or starting identity>** — the exact bottleneck in earlier work or the classical equation/property the authors started from.
2. **<Specific mathematical or design move>** — the concrete trick, conditioning step, normalization, or parameterization that bridged the gap (show brief intermediate math in $...$ where helpful).
3. **<Landing on this exact form>** — how that move produces the exact formula or mechanism here and why it beats the obvious alternative.
Under 360 words. Refer to "the authors" or "the paper" (never "your method"). Write math tightly like $x_t$ or $$...$$ with NO spaces immediately inside $...$ and NEVER inside backticks. Check every sign, exponent, and symbol against the paper context; never invent claims."""

LANTERN_EQUATION_TASK = """Walk a smart learner carefully through this equation from the paper. Use this exact markdown shape:
**In plain words** 2 to 3 crisp sentences on what this equation computes and expresses intuitively.
**Symbol by symbol** bullet list explaining EACH distinct variable, subscript, superscript, and operator that ACTUALLY appears in this equation (list each symbol ONCE; never invent symbols absent from the equation; if the extracted PDF text has minor OCR noise like stray `X` for $\\sum$ or brace pieces for $\\underbrace$, use the clean math from the paper context instead of explaining OCR noise), formatted like - $\\Sigma_z$: what it stands for in this paper.
**Intuition** 1 to 2 sentences on what each term pushes the model to do (or what breaks if a key factor/term is removed).
#### How a researcher arrived here
A numbered list (3 to 4 crisp steps, no blank lines between items) tracing the exact intellectual and mathematical path an AI researcher took to invent or derive this equation. Give each step a SPECIFIC, concrete bold title tailored to this equation (NOT generic labels):
1. **<Specific bottleneck or classical starting equation>** — what failed in the naive approach, or what known law/identity/prior equation the authors started from.
2. **<Key algebraic or modeling insight>** — the exact variance analysis, substitution, conditioning, bound, or decomposition that unlocks the problem (include intermediate math in $...$ where helpful).
3. **<Why this exact formula>** — how those steps simplify into this exact equation on screen and why this form was chosen over alternatives.
Under 400 words. Refer to "the authors" or "the paper" (never "your method"). Write math tightly like $x_t$ or $$...$$ with NO spaces immediately inside $...$ and NEVER inside backticks. Verify every exponent, sign, and formula against the paper context and standard mathematics."""

HORIZON_QUERIES = """Give 3 arXiv search queries for newer work related to this paper: follow-ups, rivals, and the
same problem solved another way. Each query is 2 to 4 keywords, not a sentence. Answer with ONE JSON object only:
{"queries": ["...", "...", "..."]}"""

HORIZON_TASK = """You help a learner see where this paper can go next. Answer with ONE JSON object only:
{"ideas": [{"title": "4 to 8 words", "idea": "2 sentences: the new idea", "why": "one sentence: why it could work", "try": "one sentence: the smallest experiment that would test it", "builds_on": "one sentence copied exactly from the paper that the idea grows from"}],
 "workarounds": [{"limit": "a limit of this paper", "fix": "a practical way around it"}],
 "papers": [{"n": a number from the FOUND PAPERS list, "why": "one sentence: what it adds or how it relates"}]}
Give 3 or 4 ideas, 2 or 3 workarounds, and up to 6 papers taken only from the list (none if the list is empty)."""

ASK_TASK = ("The learner asks you a question while reading. Answer it in under 240 words of clear markdown, "
            "from the paper first. If they ask how an equation was derived, show the key steps cleanly using $...$ or $$...$$ "
            "(never wrap math in backticks). If the paper does not say, say so, then give your best short explanation.")


_HAS_MATH_RE = re.compile(
    r"\$[^$\n]{1,300}\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|"
    r"\\(?:frac|sum|prod|int|mathbb|mathcal|theta|alpha|beta|gamma|sigma|Sigma|lambda|tau|nabla|partial|le|ge|approx|equiv|sim)\b"
)
_SUBSTANTIVE_MATH_RE = re.compile(
    r"\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|"
    r"\\(?:frac|sum|prod|int|sqrt|mathbb|mathcal|nabla|partial|leftarrow|rightarrow|sim|approx|equiv|propto|arg|min|max|exp|log|softmax|mathrm\{KL\}|text\{KL\}|tilde|hat|bar|overline)\b|"
    r"\$[^$\n]{0,120}(?:=|\\leftarrow|\\sim|\\approx|\\propto|\\frac|\\sum|\\prod|\\int|\\nabla|\\partial|\\mathbb|\\mathcal)[^$\n]{0,120}\$"
)
_INLINE_MATH_SPAN_RE = re.compile(r"\$([^$\n]{1,200})\$")
_SCORE_ONLY_MATH_RE = re.compile(r"^\s*(?:\\(?:le|ge|pm|approx|times)\s*)?[\d.,]+(?:\s*(?:\\pm|\\times)\s*[\d.,]+)?\s*(?:\\%|%|x|×)?\s*(?:\([^)]*\))?\s*$")
_BENCH_CITE_RE = re.compile(r"\[\d+\]")
_PADDED_INLINE_DOLLAR_RE = re.compile(
    r"(?:^|(?<=[\s(\[:\"']))(?<!\$)\$([ \t]+([^\s$](?:[^$\n]*?[^\s$\\])?)[ \t]*|[ \t]*([^\s$](?:[^$\n]*?[^\s$\\])?)[ \t]+)\$(?!\$)(?=$|[\s)\],.;:!?'\"])"
)
_BACKTICK_TEX_RE = re.compile(r"`(\s*(?:\$\$?[\s\S]+?\$\$?|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|[^`\n]*\\(?:frac|sum|prod|int|sqrt|mathbb|mathcal|theta|alpha|beta|gamma|sigma|Sigma|lambda|tau|nabla|partial|exp|log|cdot|times|le|ge|leq|geq|approx|equiv|sim|bar|hat|tilde|vec|bm|mathbf|mathrm|text|overline|leftarrow|rightarrow|varepsilon|epsilon|mu|delta|Delta|pi|phi|varphi|omega|Omega|ell)[^`\n]*)\s*)`")


def _para_has_math(text: str) -> bool:
    """Return True when a paragraph has substantive math/formulas (not just a benchmark score table)."""
    if not text or not _HAS_MATH_RE.search(text):
        return False
    # Raw benchmark comparison tables (many [12] citations + numeric ±/≤ cells) should not trigger equation derivations
    if len(_BENCH_CITE_RE.findall(text)) >= 4 and not re.search(r"\\(?:frac|sum|prod|int|nabla|partial|leftarrow)\b|\$\$", text):
        return False
    if _SUBSTANTIVE_MATH_RE.search(text):
        return True
    # Otherwise require >= 2 non-trivial math spans (ignore pure numeric score cells like `$\le 5.40$` or `$9.46\pm 0.11$`)
    real_spans = [m.group(1).strip() for m in _INLINE_MATH_SPAN_RE.finditer(text)
                  if not _SCORE_ONLY_MATH_RE.match(m.group(1))]
    return len(real_spans) >= 2


def _clean_lantern_math(text: str) -> str:
    """Normalize LLM math formatting quirks so KaTeX always renders cleanly (tight $...$, no backticked TeX)."""
    if not text:
        return text
    # 1. Unwrap backticked LaTeX like `$\Sigma_z$` or `\Sigma_z`
    def _unwrap_bt(m: re.Match) -> str:
        inner = m.group(1).strip()
        if (inner.startswith("$") and inner.endswith("$")) or (inner.startswith("\\(") and inner.endswith("\\)")) or (inner.startswith("\\[") and inner.endswith("\\]")):
            return inner
        return f"${inner}$"
    text = _BACKTICK_TEX_RE.sub(_unwrap_bt, text)

    # 2. Tighten space-padded inline math like `$ \Sigma $` -> `$\Sigma$` while keeping currency like `$ 5 and $ 10` safe
    def _tighten_dollar(m: re.Match) -> str:
        body = (m.group(2) or m.group(3) or "").strip()
        if not body:
            return m.group(0)
        # Skip currency or plain English spans
        if re.match(r"^\d[\d,.]*[KMBkmb]?(?:\s+[A-Za-z]{2,})?$", body):
            return m.group(0)
        plain = re.sub(r"\\(?:text|mathrm|mathbf|mathcal|mathbb|operatorname)\{[^{}]*\}", " ", body)
        plain = re.sub(r"\\[A-Za-z]+", " ", plain)
        if re.search(r"(?:^|[\s,;:(])[A-Za-z]{3,}(?:[\s,;:-]+[A-Za-z]{3,}){3,}", plain):
            return m.group(0)
        # Tighten if it has TeX commands, math operators, or is a short math symbol (<= 10 chars, e.g. `L`, `Q`, `x_t`)
        if "\\" in body or re.search(r"[_^=<>+\-*/|{}()\[\]]", body) or re.match(r"^[A-Za-z](?:[A-Za-z0-9]{0,2})?$", body):
            return f"${body}$"
        return m.group(0)
    text = _PADDED_INLINE_DOLLAR_RE.sub(_tighten_dollar, text)
    return text


# ---------------------------------------------------------------- the paper as paragraphs


def paragraphs(sections: list[dict]) -> tuple[list[dict], list[dict]]:
    """Cut the sections into paragraphs. Short lines without a full stop are sub-headings (kind 'h')."""
    paras: list[dict] = []
    secs: list[dict] = []
    for si, s in enumerate(sections):
        secs.append({"title": s["title"], "first": len(paras)})
        for raw in re.split(r"\n\s*\n", s["text"]):
            t = re.sub(r"[ \t]+", " ", raw).strip()
            if t.startswith("|"):  # a table: real rows keep their lines; one cell per line (arXiv HTML) becomes one row
                lines = [ln.strip() for ln in t.split("\n") if ln.strip()]
                t = "\n".join(lines) if all(ln.count("|") >= 2 for ln in lines) else " ".join(lines)
            else:
                t = re.sub(r"\s*\n\s*", " ", t)
            if not t:
                continue
            if re.match(r"^#{1,6} ", t):
                paras.append({"sec": si, "kind": "h", "text": t.lstrip("# ").strip()})
                continue
            if len(t) < 90 and not re.search(r"[.!?:]$", t) and "|" not in t:
                paras.append({"sec": si, "kind": "h", "text": t})
                continue
            if (len(t) < 60 and paras and paras[-1]["kind"] == "p" and paras[-1]["sec"] == si
                    and not paras[-1]["text"].startswith("|") and not t.startswith("|")):
                paras[-1]["text"] += " " + t  # a stray fragment joins the paragraph before it
                continue
            for piece in _split_long(t):
                paras.append({"sec": si, "kind": "p", "text": piece})
    paras = paras[:MAX_PARAS]
    for i, p in enumerate(paras):
        p["i"] = i
    secs = [x for x in secs if x["first"] < len(paras)]
    return paras, secs


def _split_long(t: str, size: int = 1500) -> list[str]:
    if len(t) <= size:
        return [t]
    out, cur = [], ""
    for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z(\[])", t):
        if cur and len(cur) + len(sent) > 900:
            out.append(cur.strip())
            cur = ""
        cur += sent + " "
    if cur.strip():
        out.append(cur.strip())
    return out


def _norm(text: str) -> tuple[str, list[int]]:
    """Lower case, one space for any run of white space; plus where each kept character came from."""
    out, idx, space = [], [], True
    for k, ch in enumerate(text):
        if ch.isspace():
            if not space:
                out.append(" ")
                idx.append(k)
            space = True
        else:
            out.append(ch.lower())
            idx.append(k)
            space = False
    return "".join(out), idx


_WORD = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


def _sentences(text: str):
    # a sentence ends at . ! ? followed by white space or the end, so 61.4% and e.g. 2.5x stay in one piece
    for m in re.finditer(r"\S.*?(?:[.!?]+(?=\s|$)|$)", text, re.S):
        s, e = m.start(), m.end()
        while s < e and text[s].isspace():
            s += 1
        if e - s > 8:
            yield s, e, text[s:e]


class Locator:
    """Finds a quoted sentence in the paper: exact match first, then the sentence with the most words in common."""

    def __init__(self, paras: list[dict]):
        self.paras = [p for p in paras if p["kind"] == "p"]
        self.norm = {p["i"]: _norm(p["text"]) for p in self.paras}

    def find(self, quote: str, near_number: str = "") -> dict | None:
        q = " ".join((quote or "").lower().split()).strip(" .\"'“”‘’")
        if len(q) >= 12:
            for probe in (q, q[:90], q[-90:]):
                if len(probe) < 12:
                    continue
                for p in self.paras:
                    n, idx = self.norm[p["i"]]
                    k = n.find(probe)
                    if k >= 0:  # widen to whole sentences, so a match on the tail of a quote never starts mid-word
                        s, e = idx[k], idx[k + len(probe) - 1] + 1
                        for ss, ee, _ in _sentences(p["text"]):
                            if ss <= s < ee:
                                s = ss
                            if ss < e <= ee:
                                e = ee
                        return {"i": p["i"], "s": s, "e": e}
        words = set(_WORD.findall(q))
        if len(words) < 3 and not near_number:
            return None
        best, where = 0.0, None
        for p in self.paras:
            for s, e, sent in _sentences(p["text"]):
                low = sent.lower()
                sw = set(_WORD.findall(low))
                if not sw:
                    continue
                score = len(words & sw) / max(1, len(words))
                if near_number and near_number in low:
                    score += 0.6
                if score > best:
                    best, where = score, {"i": p["i"], "s": s, "e": e}
        return where if best >= 0.55 else None


def has_number(text: str, num: str) -> bool:
    """num appears as a whole number: 1 is not found inside 41.0, 3.5 is found in $3.5$."""
    return bool(num) and re.search(r"(?<![0-9.])" + re.escape(num) + r"(?![0-9])", text.replace(",", "")) is not None


def first_number(value: str) -> str:
    m = re.search(r"\d+(?:[.,]\d+)?", value or "")
    return m.group(0).replace(",", "") if m else ""


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    return f"{text[:head].rstrip()}\n[...]\n{text[-(limit - head):].lstrip()}"


def _listify(x, n: int) -> list:
    return [v for v in x if v][:n] if isinstance(x, list) else []


def _s(x, n: int = 600) -> str:
    return re.sub(r"\s+", " ", str(x)).strip()[:n] if isinstance(x, (str, int, float)) else ""


# ---------------------------------------------------------------- manager


class StudyManager:
    def __init__(self, hub):
        self.hub = hub
        self.home = Path(hub.cfg.data_dir) / "studies"
        self.home.mkdir(parents=True, exist_ok=True)
        self.studies: dict[str, dict] = {}
        self.tasks: dict[tuple[str, str], asyncio.Task] = {}
        self.explaining: dict[tuple[str, int], asyncio.Task] = {}
        self._papers: OrderedDict[str, dict] = OrderedDict()
        self._explains: OrderedDict[str, dict] = OrderedDict()
        self._regions_cache: OrderedDict[str, list[dict]] = OrderedDict()
        self._pack_tasks: dict[str, asyncio.Task] = {}
        self._cache_limit = 20
        self._remote: dict[str, dict] = {}
        self._remote_ts: float = 0.0
        self._remote_err: str = ""
        for f in sorted(self.home.glob("*/study.json")):
            try:
                st = json.loads(f.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if st.get("status") == "fetching":
                st["status"], st["error"] = "failed", "the hub restarted while the paper was being fetched"
            for g in st.get("guides", {}).values():
                if g.get("state") == "working":
                    g["state"], g["error"] = "stopped", "the hub restarted while this guide was working"
            self.studies[st["id"]] = st

    async def close(self) -> None:
        tasks = list(self.tasks.values()) + list(self.explaining.values()) + list(self._pack_tasks.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    # ------------------------------------------------------------ files

    def _dir(self, sid: str) -> Path:
        return self.home / sid

    def _save(self, st: dict, emit: bool = True) -> None:
        d = self._dir(st["id"])
        atomic_write_json(d / "study.json", st)
        if emit:
            bus = getattr(self.hub, "bus", None)
            if bus is not None:
                try:
                    bus.emit("study.updated", {"id": st["id"], "study": self._summary(st)}, ephemeral=True)
                except Exception:
                    pass

    def _put_paper_cache(self, sid: str, paper: dict) -> None:
        self._papers[sid] = paper
        self._papers.move_to_end(sid)
        while len(self._papers) > self._cache_limit:
            self._papers.popitem(last=False)

    def paper(self, sid: str) -> dict:
        self.get(sid)
        if sid not in self._papers:
            try:
                p = json.loads((self._dir(sid) / "paper.json").read_text("utf-8"))
                self._put_paper_cache(sid, p)
            except (OSError, ValueError):
                raise ApiError(409, "the paper is not ready yet") from None
        else:
            self._papers.move_to_end(sid)
        return self._papers[sid]

    def _explained(self, sid: str) -> dict:
        if sid not in self._explains:
            try:
                self._explains[sid] = json.loads((self._dir(sid) / "explains.json").read_text("utf-8"))
            except (OSError, ValueError):
                self._explains[sid] = {}
            self._explains.move_to_end(sid)
            while len(self._explains) > self._cache_limit:
                self._explains.popitem(last=False)
        else:
            self._explains.move_to_end(sid)
        return self._explains[sid]

    def _regions(self, sid: str) -> list[dict]:
        if sid not in self._regions_cache:
            try:
                raw = json.loads((self._dir(sid) / "regions.json").read_text("utf-8"))
                self._regions_cache[sid] = raw if isinstance(raw, list) else []
            except (OSError, ValueError):
                self._regions_cache[sid] = []
            self._regions_cache.move_to_end(sid)
            while len(self._regions_cache) > self._cache_limit:
                self._regions_cache.popitem(last=False)
        else:
            self._regions_cache.move_to_end(sid)
        return self._regions_cache[sid]

    def _save_region(self, sid: str, rec: dict) -> None:
        regs = self._regions(sid)
        bb = rec.get("bbox") or []
        pg = rec.get("page")
        out = [
            r for r in regs
            if not (
                r.get("page") == pg
                and isinstance(r.get("bbox"), list)
                and len(r["bbox"]) == 4
                and len(bb) == 4
                and all(abs(r["bbox"][k] - bb[k]) < 0.025 for k in range(4))
            )
        ]
        out.append(rec)
        if len(out) > 120:
            out = out[-120:]
        self._regions_cache[sid] = out
        if self._dir(sid).is_dir():
            atomic_write_json(self._dir(sid) / "regions.json", out)

    def _summary(self, s: dict) -> dict:
        return (
            {k: s.get(k) for k in ("id", "title", "status", "created_ts")}
            | {
                "guides": {g: v.get("state") for g, v in (s.get("guides") or {}).items()},
                "on_box": s["id"] in self.studies,
                "in_cloud": s["id"] in self._remote,
            }
        )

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

    def _cloud_mirror(self, st: dict) -> bool:
        """Persist an analyzed paper (study.json, paper.json, explains.json, studies/index.json) to private HF dataset."""
        if getattr(self.hub.cfg, "demo", False):
            return False
        sync = self._sync()
        if not sync or not sync.token():
            return False
        sid = st["id"]
        meta = {**self._summary(st), "in_cloud": True, "on_box": False}
        self._remote[sid] = meta
        index_rows = sorted(self._remote.values(), key=lambda x: -(x.get("created_ts") or 0))
        d = self._dir(sid)
        items: dict[str, object] = {
            f"studies/{sid}/study.json": d / "study.json",
            "studies/index.json": json.dumps(index_rows, indent=1, ensure_ascii=False).encode("utf-8"),
        }
        if (d / "paper.json").is_file():
            items[f"studies/{sid}/paper.json"] = d / "paper.json"
        if (d / "explains.json").is_file():
            items[f"studies/{sid}/explains.json"] = d / "explains.json"
        if (d / "regions.json").is_file():
            items[f"studies/{sid}/regions.json"] = d / "regions.json"
        assets_dir = d / "assets"
        if assets_dir.is_dir():
            budget = 12 * 2**20
            for af in sorted(assets_dir.iterdir()):
                if not af.is_file() or not study_docs.ASSET_NAME_RE.fullmatch(af.name):
                    continue
                sz = af.stat().st_size
                if sz <= budget:
                    items[f"studies/{sid}/assets/{af.name}"] = af
                    budget -= sz
        sync.mirror_later(items, f"sabha study: {st.get('title') or sid}")
        return True

    def _cloud_delete(self, sid: str) -> None:
        if getattr(self.hub.cfg, "demo", False):
            return
        sync = self._sync()
        if not sync or not sync.token():
            return
        index_rows = sorted(self._remote.values(), key=lambda x: -(x.get("created_ts") or 0))
        paths = [f"studies/{sid}/study.json", f"studies/{sid}/paper.json", f"studies/{sid}/explains.json"]
        extra = {"studies/index.json": json.dumps(index_rows, indent=1, ensure_ascii=False).encode("utf-8")}
        if hasattr(sync, "delete_paths_later"):
            sync.delete_paths_later(paths, extra_adds=extra, message=f"sabha study: remove {sid}")
        else:
            sync.mirror_later(extra, f"sabha study: remove {sid}")

    def refresh_cloud(self, force: bool = False) -> dict:
        """Fetch studies/index.json from the owner's private HF dataset so saved papers outlive any Colab/Kaggle box."""
        if getattr(self.hub.cfg, "demo", False):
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
                p = hf_hub_download(repo, "studies/index.json", repo_type="dataset", token=tok,
                                    local_dir=str(cache_dir), force_download=force)
                data = json.loads(Path(p).read_text("utf-8"))
                if isinstance(data, list):
                    rows = data
            except Exception:
                api = sync.api()
                files = [f for f in api.list_repo_files(repo, repo_type="dataset") if re.fullmatch(r"studies/[^/]+/study\.json", f)]
                for f in files[:40]:
                    try:
                        sp = hf_hub_download(repo, f, repo_type="dataset", token=tok, local_dir=str(cache_dir), force_download=force)
                        raw = json.loads(Path(sp).read_text("utf-8"))
                        if isinstance(raw, dict) and raw.get("id"):
                            rows.append(self._summary(raw))
                    except Exception:
                        continue
            next_map: dict[str, dict] = {}
            for r in rows:
                if isinstance(r, dict) and r.get("id"):
                    next_map[r["id"]] = {**r, "in_cloud": True}
            self._remote = next_map
            self._remote_ts = time.time()
            self._remote_err = ""
        except Exception as e:
            self._remote_err = str(e)[:220]
            log.warning("study cloud refresh: %s", e)
        return self._cloud_status()

    def pull_from_cloud(self, sid: str) -> dict:
        if sid in self.studies:
            return self.studies[sid]
        sync = self._sync()
        if not sync or not sync.token():
            raise ApiError(404, "study not found")
        from .drive import _hf_symbols

        _, _, hf_hub_download = _hf_symbols()
        if not sync.state.get("linked"):
            sync.link()
        repo = sync.state.get("repo")
        tok = sync.token()
        dest = self._dir(sid)
        dest.mkdir(parents=True, exist_ok=True)
        cache_dir = self.home / "_cloud_cache"
        try:
            sp = hf_hub_download(repo, f"studies/{sid}/study.json", repo_type="dataset", token=tok, local_dir=str(cache_dir))
            shutil.copy2(sp, dest / "study.json")
        except Exception as e:
            raise ApiError(404, f"could not pull study {sid} from cloud: {str(e)[:160]}") from None
        for fname in ("paper.json", "explains.json", "regions.json"):
            try:
                fp = hf_hub_download(repo, f"studies/{sid}/{fname}", repo_type="dataset", token=tok, local_dir=str(cache_dir))
                shutil.copy2(fp, dest / fname)
            except Exception:
                pass
        # Restore extracted figure assets if referenced in paper.json
        try:
            pjson = json.loads((dest / "paper.json").read_text("utf-8"))
            figs = [x.get("img") for x in (pjson.get("paras") or []) if x.get("kind") in ("fig", "eq") and x.get("img")]
            if figs:
                (dest / "assets").mkdir(parents=True, exist_ok=True)
                for img_name in figs[:study_docs.MAX_FIGURES + study_docs.MAX_EQUATIONS]:
                    if not study_docs.ASSET_NAME_RE.fullmatch(str(img_name)):
                        continue
                    try:
                        ap = hf_hub_download(repo, f"studies/{sid}/assets/{img_name}", repo_type="dataset", token=tok, local_dir=str(cache_dir))
                        shutil.copy2(ap, dest / "assets" / img_name)
                    except Exception:
                        pass
        except Exception:
            pass
        st = json.loads((dest / "study.json").read_text("utf-8"))
        self.studies[sid] = st
        return st

    def get(self, sid: str) -> dict:
        st = self.studies.get(sid)
        if st is None:
            raise ApiError(404, "study not found")
        return st

    def get_or_pull(self, sid: str) -> dict:
        if sid in self.studies:
            return self.studies[sid]
        if sid in self._remote or self._sync_token():
            return self.pull_from_cloud(sid)
        raise ApiError(404, "study not found")

    def save_now(self, sid: str) -> dict:
        """Explicitly save study, paper, and Lantern explanations to disk and mirror to HF cloud if linked."""
        st = self.get_or_pull(sid)
        self._save(st)
        d = self._dir(sid)
        if sid in self._explains:
            atomic_write_json(d / "explains.json", self._explains[sid])
        mirrored = self._cloud_mirror(st)
        cl = self._cloud_status()
        return {"ok": True, "id": sid, "saved_local": True, "in_cloud": mirrored or (sid in self._remote), "cloud": cl}

    def list(self) -> list[dict]:
        merged: dict[str, dict] = {}
        for sid, r in self._remote.items():
            merged[sid] = {**r, "in_cloud": True, "on_box": False}
        for sid, s in self.studies.items():
            merged[sid] = {**merged.get(sid, {}), **self._summary(s), "on_box": True, "in_cloud": sid in self._remote}
        return sorted(merged.values(), key=lambda s: s.get("created_ts", 0), reverse=True)

    # ------------------------------------------------------------ REST actions

    def _new_study_record(self, *, title: str, source: str, question: str, want: list[str],
                          source_kind: str = "", filename: str = "") -> dict:
        return {
            "id": new_id("st"),
            "title": short(title or "Document", 80),
            "source": source.strip(),
            "source_kind": source_kind,
            "filename": filename,
            "question": question.strip()[:1500],
            "status": "fetching",
            "error": "",
            "note": "getting the document",
            "created_ts": now(),
            "paper": None,
            "guides": {
                g: {
                    "state": ("ready" if g == "lantern" else "waiting") if g in want else "off",
                    "note": "", "error": "", "tour": [], "extra": {},
                }
                for g in GUIDES
            },
        }

    def create(self, body: dict) -> dict:
        source = body.get("source") if isinstance(body.get("source"), str) else ""
        text = body.get("text") if isinstance(body.get("text"), str) else ""
        drive_file = body.get("drive_file") if isinstance(body.get("drive_file"), str) else ""
        if not source.strip() and not text.strip() and not drive_file.strip():
            raise ApiError(400, "give a source (arXiv id or link), upload a PDF/doc, pick a Drive file, or paste text")
        if len(text) > 600_000:
            raise ApiError(400, "document text is too long (limit 600,000 characters)")
        want = body.get("guides")
        want = [g for g in want if g in GUIDES] if isinstance(want, list) else list(GUIDES)
        question = body.get("question") if isinstance(body.get("question"), str) else ""

        file_path: Path | None = None
        filename = ""
        if drive_file.strip():
            drive = getattr(self.hub, "drive", None)
            if drive is None:
                raise ApiError(400, "Drive is not available on this box")
            entry = drive.get(drive_file.strip())
            p = drive.path_of(entry)
            if not p.is_file():
                raise ApiError(404, f"{drive_file.strip()} is not on this box yet — sync Drive first")
            file_path = p
            filename = entry["name"]

        st = self._new_study_record(
            title=filename or source.strip() or "Pasted document",
            source=source.strip() or (f"drive:{filename}" if filename else ""),
            question=question,
            want=want,
            source_kind="drive" if filename else "",
            filename=filename,
        )
        self.studies[st["id"]] = st
        self._save(st)
        self._spawn(st["id"], "_fetch", self._fetch(st, text, file_path=file_path, filename=filename))
        return st

    async def create_from_upload(self, filename: str, data: bytes, *, question: str = "", guides=None) -> dict:
        clean = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]+', "_", Path(filename or "document.pdf").name).strip(" ._") or "document.pdf"
        ext = Path(clean).suffix.lower()
        if not data:
            raise ApiError(400, "uploaded file is empty")
        if len(data) > study_docs.MAX_UPLOAD_BYTES:
            raise ApiError(413, f"file is too large (max {study_docs.MAX_UPLOAD_BYTES // (2**20)} MB)")
        if ext not in study_docs.SUPPORTED_EXTS and data[:5] != b"%PDF-":
            raise ApiError(400, f"unsupported file type '{ext or 'unknown'}' (supported: PDF, DOCX, PPTX, MD, TXT, HTML, TEX)")
        if data[:5] == b"%PDF-" and ext != ".pdf":
            clean = Path(clean).stem + ".pdf"
            ext = ".pdf"
        want = [g for g in guides if g in GUIDES] if isinstance(guides, list) else list(GUIDES)
        st = self._new_study_record(
            title=Path(clean).stem.replace("_", " ").replace("-", " ").strip() or clean,
            source=f"upload:{clean}",
            question=question,
            want=want,
            source_kind=ext.lstrip(".") or "upload",
            filename=clean,
        )
        d = self._dir(st["id"])
        dest = d / ("source.pdf" if ext == ".pdf" else f"upload{ext}")
        await asyncio.to_thread(atomic_write_bytes, dest, data)
        self.studies[st["id"]] = st
        self._save(st)
        self._spawn(st["id"], "_fetch", self._fetch(st, "", file_path=dest, filename=clean))
        return st

    def _spawn(self, sid: str, key: str, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks[(sid, key)] = task
        task.add_done_callback(lambda _t: self.tasks.pop((sid, key), None))

    def run_guide(self, sid: str, guide: str) -> dict:
        st = self.get(sid)
        if guide not in WORK:
            raise ApiError(400, "only atlas, vernier and horizon run ahead; Lantern works when you step to a paragraph")
        if st["status"] != "ready":
            raise ApiError(409, "the paper is not ready yet")
        if (sid, guide) in self.tasks:
            return st
        self._spawn(sid, guide, self._guide(st, guide))
        return st

    async def stop(self, sid: str) -> dict:
        st = self.get(sid)
        mine = [t for (s, _), t in self.tasks.items() if s == sid]
        for t in mine:
            t.cancel()
        if mine:
            await asyncio.wait(mine, timeout=5)
        return st

    async def delete(self, sid: str) -> None:
        in_local = sid in self.studies
        in_remote = sid in self._remote
        if not in_local and not in_remote:
            raise ApiError(404, "study not found")
        if in_local:
            await self.stop(sid)
            self.studies.pop(sid, None)
        self._remote.pop(sid, None)
        self._papers.pop(sid, None)
        self._explains.pop(sid, None)
        shutil.rmtree(self._dir(sid), ignore_errors=True)
        if in_remote:
            self._cloud_delete(sid)

    # ------------------------------------------------------------ fetch, then the guides start

    async def _fetch(self, st: dict, text: str, *, file_path: Path | None = None, filename: str = "") -> None:
        try:
            d = self._dir(st["id"])
            raw = await asyncio.to_thread(
                study_docs.ingest_study_document, d,
                source=st["source"], text=text, file_path=file_path, filename=filename,
            )
            paras = raw["paras"]
            secs = raw["sections"]
            if not any(p["kind"] in ("p", "fig", "eq") for p in paras):
                raise webtools.WebError("no paragraphs or figures were found in the document")
            n_figs = sum(1 for p in paras if p["kind"] == "fig")
            n_eqs = sum(1 for p in paras if p["kind"] == "eq")
            paper = {
                "title": raw["title"],
                "authors": raw["authors"][:16],
                "url": raw["url"],
                "abstract": raw["abstract"][:3000],
                "sections": secs,
                "paras": paras,
                "has_pdf": bool(raw.get("has_pdf")),
                "page_count": int(raw.get("page_count") or 0),
                "page_sizes": raw.get("page_sizes") or [],
                "source_kind": raw.get("source_kind") or st.get("source_kind") or "",
                "filename": raw.get("filename") or st.get("filename") or "",
                "n_figures": n_figs,
                "n_equations": n_eqs,
            }
            atomic_write_json(d / "paper.json", paper)
            self._put_paper_cache(st["id"], paper)
            st["paper"] = {
                "title": paper["title"],
                "authors": paper["authors"],
                "url": paper["url"],
                "abstract": paper["abstract"],
                "n_paras": len(paras),
                "n_words": sum(len(p["text"].split()) for p in paras if p["kind"] == "p"),
                "n_sections": len(secs),
                "n_figures": n_figs,
                "n_equations": n_eqs,
                "has_pdf": paper["has_pdf"],
                "page_count": paper["page_count"],
                "source_kind": paper["source_kind"],
                "filename": paper["filename"],
            }
            st["title"] = short(paper["title"], 120)
            st["status"], st["note"] = "ready", ""
            self._save(st)
            self._cloud_mirror(st)
        except asyncio.CancelledError:
            st["status"], st["error"], st["note"] = "failed", "stopped while getting the document", ""
            self._save(st)
            raise
        except (webtools.WebError, ValueError) as e:
            st["status"], st["error"], st["note"] = "failed", str(e), ""
            self._save(st)
            return
        except Exception as e:  # keep the hub alive whatever a paper does
            log.exception("study %s fetch failed", st["id"])
            st["status"], st["error"], st["note"] = "failed", f"unexpected error: {e}", ""
            self._save(st)
            return
        for g in WORK:
            if st["guides"][g]["state"] == "waiting":
                self._spawn(st["id"], g, self._guide(st, g))
        # Auto-pack all Lantern explanations concurrently in the background so `.sabha` is ready as soon as Lantern finishes!
        if st["guides"].get("lantern", {}).get("state") != "off":
            try:
                self.explain_all(st["id"])
            except Exception as e:
                log.warning("study %s auto explain_all: %s", st["id"], e)

    async def _guide(self, st: dict, guide: str) -> None:
        g = st["guides"][guide]
        g.update(state="working", error="", note="reading the paper", started_ts=now(), ended_ts=None)
        self._save(st)
        try:
            await self._wait_model(st, guide)
            await getattr(self, "_" + guide)(st, g)
            g["state"], g["note"] = "done", ""
        except asyncio.CancelledError:
            g["state"], g["note"], g["error"] = "stopped", "", "stopped"
            raise
        except (ChatError, webtools.WebError, ApiError) as e:
            g["state"], g["note"], g["error"] = "failed", "", str(e)
        except Exception as e:
            log.exception("study %s guide %s failed", st["id"], guide)
            g["state"], g["note"], g["error"] = "failed", "", f"unexpected error: {e}"
        finally:
            g["ended_ts"] = now()
            self._save(st)
            self._cloud_mirror(st)

    # ------------------------------------------------------------ models

    def _model(self, guide: str) -> dict:
        model = _pick_model(self.hub, SEAT.get(guide, "reader"))
        if model is None:
            raise ChatError("no model is loaded on this box yet")
        router = getattr(self.hub, "router", None)
        routed = router.should_route_model(model) if router else None
        return routed or model

    async def _wait_model(self, st: dict, guide: str) -> None:
        deadline = now() + 1800
        g = st["guides"].get(guide, {})
        while now() < deadline:
            m = _pick_model(self.hub, SEAT.get(guide, "reader"))
            if m is not None and m.get("status") != "starting":
                return
            note = f"waiting for {m['name'] if m else 'a model'} to finish loading"
            if g.get("note") != note:
                g["note"] = note
                self._save(st)
            await asyncio.sleep(3)
        raise ChatError("the model was still loading after 30 minutes")

    def _emit_ephemeral(self, type_: str, data: dict) -> None:
        bus = getattr(self.hub, "bus", None)
        if bus is not None:
            try:
                bus.emit(type_, data, ephemeral=True)
            except Exception:
                pass

    async def _ask(self, st: dict, guide: str, user: str, max_tokens: int, step: str, on_delta=None) -> str:
        model = self._model(guide)
        system = BASE_RULES.format(name=NAMES[guide], role=ROLES[guide])
        if model.get("kind") == "mock":
            out = await self._mock(st, guide, step, user)
            if on_delta is not None and out:
                on_delta(out)
            return out
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        path = exchanges.path_for(self.hub.cfg.data_dir, "study", st["id"])
        on_piece = (lambda kind, piece: on_delta(piece) if kind == "text" and piece else None) if on_delta else None
        prio = "high" if (step == "ask" or step.startswith("paragraph")) else "bg"
        with exchanges.recording(path, track=NAMES[guide], asked=NAMES[guide], step=step, round=0,
                                 title=(st.get("title") or "")[:120]):
            text, thinking, _ = await stream_chat(self.hub.http, model, msgs, on_piece=on_piece,
                                                  max_tokens=max_tokens, timeout_s=600, priority=prio)
        text = strip_think(text).strip()
        if not text and thinking:
            raise ChatError("the model spent its whole turn thinking and said nothing")
        return text

    async def _ask_json(self, st: dict, guide: str, user: str, max_tokens: int, step: str) -> dict:
        for attempt in (1, 2):
            text = await self._ask(st, guide, user if attempt == 1 else user + "\n\nReply with the JSON object only.",
                                   max_tokens, step)
            obj = _parse_json_obj(text)
            if obj:
                return obj
        raise ChatError(f"{NAMES[guide]} did not answer in the expected shape")

    # ------------------------------------------------------------ the paper text a guide sees

    def _header(self, st: dict) -> str:
        p = st["paper"] or {}
        head = f"PAPER: {p.get('title', '')}\nAUTHORS: {', '.join((p.get('authors') or [])[:6]) or 'not given'}\n"
        head += f"ABSTRACT: {_clip(p.get('abstract') or '', 1600)}\n"
        if st.get("question"):
            head += f"THE LEARNER WANTS TO KNOW: {st['question']}\n"
        return head

    def _body(self, st: dict, limit: int = PAPER_CHARS) -> str:
        paper = self.paper(st["id"])
        blocks = []
        for si, sec in enumerate(paper["sections"]):
            items = [p for p in paper["paras"] if p["sec"] == si]
            text = "\n\n".join(
                ("### " + p["text"]) if p["kind"] == "h"
                else (f"[Figure: {p.get('caption') or p['text']}]" if p["kind"] == "fig"
                      else (f"[{p['text']}]" if p["kind"] == "eq" else p["text"]))
                for p in items
            )
            blocks.append((sec["title"], text))
        total = sum(len(t) for _, t in blocks) or 1
        out = []
        for title, text in blocks:
            share = max(700, int(limit * len(text) / total)) if total > limit else len(text)
            out.append(f"## {title}\n{_clip(text, share)}")
        return "\n\n".join(out)

    # ------------------------------------------------------------ Atlas: the big picture and the tour

    async def _atlas(self, st: dict, g: dict) -> None:
        obj = await self._ask_json(st, "atlas", self._header(st) + "\nTHE PAPER:\n\n" + self._body(st)
                                   + "\n\n=== END OF THE PAPER ===\n\n" + ATLAS_TASK, 2200, "overview")
        loc = Locator(self.paper(st["id"])["paras"])
        summary = _s(obj.get("summary"), 1600)
        tour = [{"kind": "text", "title": "The big picture", "say": summary or _s(obj.get("one_line"), 400)}]
        for stop in _listify(obj.get("stops"), 9):
            if not isinstance(stop, dict) or not _s(stop.get("say")):
                continue
            tour.append({"kind": "text", "title": _s(stop.get("title"), 80) or "An important part",
                         "say": _s(stop.get("say"), 700), "quote": _s(stop.get("quote"), 500),
                         "at": loc.find(_s(stop.get("quote"), 500))})
        take = [_s(t, 240) for t in _listify(obj.get("takeaways"), 4)]
        if take:
            tour.append({"kind": "list", "title": "What to remember", "items": take})
        g["tour"] = tour
        g["extra"] = {"one_line": _s(obj.get("one_line"), 400), "summary": summary,
                      "questions": [_s(q, 200) for q in _listify(obj.get("questions"), 3)]}

    # ------------------------------------------------------------ Vernier: the numbers

    async def _vernier(self, st: dict, g: dict) -> None:
        paper = self.paper(st["id"])
        chunks, cur = [], ""
        for p in paper["paras"]:
            if p["kind"] != "p":
                continue
            if cur and len(cur) + len(p["text"]) > CHUNK_CHARS:
                chunks.append(cur)
                cur = ""
            cur += p["text"] + "\n\n"
        if cur:
            chunks.append(cur)
        chunks = [c for c in chunks if re.search(r"\d", c)][:14]
        gate = asyncio.Semaphore(4)
        done = 0

        async def part(text: str) -> list[dict]:
            nonlocal done
            async with gate:
                try:
                    obj = await self._ask_json(st, "vernier", f"PAPER: {st['paper']['title']}\n\nTHIS PART OF THE PAPER:\n\n"
                                               f"{text}\n\n=== END OF THE PART ===\n\n{VERNIER_PART}", 1100, "values")
                except ChatError:
                    obj = {}
                done += 1
                g["note"] = f"read {done} of {len(chunks)} parts"
                self._save(st)
                return [v for v in _listify(obj.get("values"), 8) if isinstance(v, dict)]

        found = [v for vs in await asyncio.gather(*(part(c) for c in chunks)) for v in vs]
        loc = Locator(paper["paras"])
        whole = " ".join(p["text"] for p in paper["paras"]).replace(",", "")
        cands, seen = [], set()
        for v in found:
            value = _s(v.get("value"), 60)
            num = first_number(value)
            if not num or not has_number(whole, num) or (num, _s(v.get("what"), 80).lower()) in seen:
                continue  # a number that is not in the paper is not reported
            at = loc.find(_s(v.get("quote"), 500), near_number=num)
            if at:
                at_text = paper["paras"][at["i"]]["text"][at["s"]:at["e"]].replace(",", "")
                if not has_number(at_text, num):
                    at = None
            if at is None and "." not in num and len(num) < 3:
                continue  # a small whole number we cannot point at proves nothing
            seen.add((num, _s(v.get("what"), 80).lower()))
            cands.append({"value": value, "what": _s(v.get("what"), 200), "compare": _s(v.get("compare"), 200),
                          "quote": _s(v.get("quote"), 500), "at": at})
        if not cands:
            g["tour"] = [{"kind": "text", "title": "No measured results",
                          "say": "This paper reports no measured results that could be found in its text. It may be a "
                                 "theory or position paper, or its numbers live only in figures."}]
            return
        g["note"] = "choosing the numbers that matter"
        self._save(st)
        listing = "\n".join(f"[{n}] {c['value']} | {c['what']}" + (f" | vs {c['compare']}" if c["compare"] else "")
                            for n, c in enumerate(cands[:40], 1))
        try:
            pick = await self._ask_json(st, "vernier", self._header(st) + "\nMEASURED VALUES:\n" + listing + "\n\n" + VERNIER_PICK,
                                        1200, "pick")
        except ChatError:
            pick = {"stops": [{"n": n} for n in range(1, min(7, len(cands)) + 1)]}
        tour = []
        if _s(pick.get("headline")):
            tour.append({"kind": "text", "title": "What the numbers say", "say": _s(pick.get("headline"), 500)})
        used = set()
        for s in _listify(pick.get("stops"), 9):
            try:
                n = int(s.get("n")) - 1
            except (TypeError, ValueError, AttributeError):
                continue
            if not 0 <= n < len(cands) or n in used:
                continue
            used.add(n)
            c = cands[n]
            tour.append({"kind": "value", "title": _s(s.get("title"), 80) or c["what"][:60], "value": c["value"],
                         "what": c["what"], "compare": c["compare"], "say": _s(s.get("why"), 600), "at": c["at"]})
        if _s(pick.get("caveat")):
            tour.append({"kind": "text", "title": "What the numbers do not show", "say": _s(pick.get("caveat"), 400)})
        g["tour"] = tour
        g["extra"] = {"found": len(cands)}

    # ------------------------------------------------------------ Horizon: where it can go next

    async def _horizon(self, st: dict, g: dict) -> None:
        p = st["paper"]
        g["note"] = "thinking of searches"
        self._save(st)
        try:
            qs = [_s(q, 80) for q in _listify((await self._ask_json(st, "horizon", self._header(st) + "\n" + HORIZON_QUERIES,
                                                                   200, "queries")).get("queries"), 3)]
        except ChatError:
            qs = []
        qs = [q for q in qs if q] or [" ".join(webtools.keywords(p["title"], 4))]
        own = webtools.ARXIV_ID.search(p.get("url") or "")
        title_key = re.sub(r"\W+", " ", p["title"]).lower().strip()
        found, seen = [], set()
        for q in qs:
            g["note"] = f"searching arXiv: {q}"
            self._save(st)
            for newest in (True, False):
                try:
                    hits = await asyncio.wait_for(asyncio.to_thread(webtools.papers, q, 5, newest), 40)
                except (webtools.WebError, asyncio.TimeoutError):
                    hits = []
                for h in hits:
                    key = re.sub(r"\W+", " ", h.get("title", "")).lower().strip()
                    if not key or key in seen or key == title_key or (own and own.group(1) in h.get("url", "")):
                        continue
                    seen.add(key)
                    found.append(h)
        found.sort(key=lambda h: h.get("date", ""), reverse=True)
        found = found[:14]
        g["note"] = "writing ideas"
        self._save(st)
        listing = "\n".join(f"[{n}] {h['title']} ({h.get('date', '')}): {_clip(h.get('abstract', ''), 300)}"
                            for n, h in enumerate(found, 1)) or "(nothing came back from the search)"
        atlas = st["guides"]["atlas"].get("extra") or {}
        user = (self._header(st) + (f"SUMMARY: {atlas['summary']}\n" if atlas.get("summary") else "")
                + "\nTHE PAPER (shortened):\n\n" + self._body(st, 18000) + "\n\n=== END OF THE PAPER ===\n\nFOUND PAPERS:\n"
                + listing + "\n\n" + HORIZON_TASK)
        obj = await self._ask_json(st, "horizon", user, 1800, "ideas")
        loc = Locator(self.paper(st["id"])["paras"])
        ideas = [i for i in _listify(obj.get("ideas"), 4) if isinstance(i, dict) and _s(i.get("idea"))]
        tour = [{"kind": "text", "title": "Where this can go",
                 "say": f"{len(ideas)} new ideas that grow out of this paper, ways around its limits, and newer work to read next."}]
        for i in ideas:
            tour.append({"kind": "idea", "title": _s(i.get("title"), 90) or "An idea", "say": _s(i.get("idea"), 600),
                         "why": _s(i.get("why"), 300), "try": _s(i.get("try"), 300),
                         "at": loc.find(_s(i.get("builds_on"), 500))})
        fixes = [{"limit": _s(w.get("limit"), 240), "fix": _s(w.get("fix"), 300)}
                 for w in _listify(obj.get("workarounds"), 3) if isinstance(w, dict) and _s(w.get("fix"))]
        if fixes:
            tour.append({"kind": "fixes", "title": "Ways around the limits", "items": fixes})
        papers, used = [], set()
        for x in _listify(obj.get("papers"), 8):
            try:
                n = int(x.get("n")) - 1
            except (TypeError, ValueError, AttributeError):
                continue
            if 0 <= n < len(found) and n not in used:
                used.add(n)
                h = found[n]
                papers.append({"title": h["title"], "url": h["url"], "date": h.get("date", ""),
                               "authors": (h.get("authors") or [])[:3], "why": _s(x.get("why"), 300)})
        for n, h in enumerate(found):  # the search found more than the model picked: keep a few for the reader
            if len(papers) >= 6:
                break
            if n not in used:
                papers.append({"title": h["title"], "url": h["url"], "date": h.get("date", ""),
                               "authors": (h.get("authors") or [])[:3], "why": ""})
        if papers:
            tour.append({"kind": "papers", "title": "Newer papers to read", "items": papers})
        g["tour"] = tour
        g["extra"] = {"queries": qs, "searched": len(found)}

    # ------------------------------------------------------------ Lantern: one paragraph at a time

    async def explain(self, sid: str, body: dict) -> dict:
        st = self.get(sid)
        paper = self.paper(sid)
        try:
            i = int(body.get("i"))
        except (TypeError, ValueError):
            raise ApiError(400, "i must be a paragraph number") from None
        if not 0 <= i < len(paper["paras"]):
            raise ApiError(400, "no such paragraph")
        refresh = bool(body.get("refresh"))
        text = await self._explain_one(st, paper, i, refresh=refresh)
        for j in self._next_paras(paper, i, 2):  # the next two are ready by the time the learner gets there
            self._explain_bg(st, paper, j)
        return {"i": i, "text": text}

    def _next_paras(self, paper: dict, i: int, n: int) -> list[int]:
        out = []
        for p in paper["paras"][i + 1:]:
            if p["kind"] in ("p", "eq"):
                out.append(p["i"])
                if len(out) >= n:
                    break
        return out

    def _explain_bg(self, st: dict, paper: dict, i: int) -> None:
        key = (st["id"], i)
        if str(i) in self._explained(st["id"]) or key in self.explaining:
            return
        task = asyncio.create_task(self._explain_store(st, paper, i))
        self.explaining[key] = task
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # a failed prefetch is retried on demand

    async def _explain_one(self, st: dict, paper: dict, i: int, refresh: bool = False, bg: bool = False) -> str:
        """One explanation per paragraph: a second asker waits for the first call; a learner who leaves does not stop it."""
        cache = self._explained(st["id"])
        if not refresh and str(i) in cache:
            return cache[str(i)]
        key = (st["id"], i)
        task = self.explaining.get(key)
        if task is None:
            task = asyncio.create_task(self._explain_store(st, paper, i, bg=bg))
            self.explaining[key] = task
        return await asyncio.shield(task)

    async def _explain_store(self, st: dict, paper: dict, i: int, bg: bool = False) -> str:
        try:
            text = await self._explain_call(st, paper, i, bg=bg)
            cache = self._explained(st["id"])
            cache[str(i)] = text
            if self._dir(st["id"]).is_dir():
                atomic_write_json(self._dir(st["id"]) / "explains.json", cache)
            st["guides"]["lantern"]["extra"] = {
                **(st["guides"]["lantern"].get("extra") or {}),
                "explained": len(cache),
            }
            self._save(st)
            if not bg:
                self._cloud_mirror(st)
            return text
        finally:
            self.explaining.pop((st["id"], i), None)

    async def _explain_call(self, st: dict, paper: dict, i: int, bg: bool = False) -> str:
        p = paper["paras"][i]
        sec = paper["sections"][p["sec"]]["title"] if p["sec"] < len(paper["sections"]) else ""
        if p["kind"] == "h":
            return f"**{p['text']}** is a heading: the paragraphs after it are about this."
        prev_items = [q["text"] for q in reversed(paper["paras"][:i]) if q["kind"] in ("p", "eq")][:3]
        prev_ctx = "\n\n".join(reversed(prev_items))
        prev = prev_items[0] if prev_items else ""
        nxt = next((q["text"] for q in paper["paras"][i + 1:] if q["kind"] in ("p", "eq")), "")
        atlas = (st["guides"]["atlas"].get("extra") or {}).get("one_line") or _clip(st["paper"]["abstract"], 600)
        sid = st["id"]
        stream_cb = None if bg else (lambda piece: self._emit_ephemeral("study.lantern_delta", {"id": sid, "i": i, "delta": piece}))  # noqa: E731
        step_prefix = "pack" if bg else ""
        if p["kind"] == "fig":
            cap = p.get("caption") or p.get("text") or "Figure"
            pg_note = f" (page {p['page']})" if p.get("page") else ""
            user = (f"PAPER: {st['paper']['title']}\nTHE PAPER IN ONE LINE: {atlas}\nSECTION: {sec}{pg_note}\n"
                    + (f"PARAGRAPH BEFORE THE FIGURE: {_clip(prev, 700)}\n" if prev else "")
                    + (f"PARAGRAPH AFTER THE FIGURE: {_clip(nxt, 700)}\n" if nxt else "")
                    + f"\nFIGURE CAPTION:\n{cap}\n\n"
                    + "Explain what this figure shows and why it matters to a smart learner. Use:\n"
                    + "**What this figure shows** 2 to 3 plain sentences.\n"
                    + "**Why it matters** 1 to 2 sentences linking it to the paper's main claim.\nUnder 160 words.")
            return _clean_lantern_math(await self._ask(st, "lantern", user, 450, f"{step_prefix} figure {i}".strip(), on_delta=stream_cb))
        if p["kind"] == "eq":
            eq_lbl = p.get("eq_num") or f"on page {p.get('page', '?')}"
            user = (f"PAPER: {st['paper']['title']}\nTHE PAPER IN ONE LINE: {atlas}\nSECTION: {sec}\n"
                    + (f"CONTEXT LEADING UP TO THE EQUATION:\n{_clip(prev_ctx, 2000)}\n" if prev_ctx else "")
                    + (f"CONTEXT RIGHT AFTER THE EQUATION:\n{_clip(nxt, 800)}\n" if nxt else "")
                    + f"\nTHE EQUATION ({eq_lbl}):\n{p['text']}\n\n{LANTERN_EQUATION_TASK}")
            return _clean_lantern_math(await self._ask(st, "lantern", user, 1050, f"{step_prefix} equation {i}".strip(), on_delta=stream_cb))
        n = sum(1 for q in paper["paras"] if q["kind"] in ("p", "eq"))
        k = sum(1 for q in paper["paras"][:i + 1] if q["kind"] in ("p", "eq"))
        has_math = _para_has_math(p.get("text") or "")
        if has_math:
            user = (f"PAPER: {st['paper']['title']}\nTHE PAPER IN ONE LINE: {atlas}\nSECTION: {sec}\n"
                    + (f"CONTEXT BEFORE THIS PARAGRAPH:\n{_clip(prev_ctx, 1600)}\n" if prev_ctx else "")
                    + (f"CONTEXT AFTER THIS PARAGRAPH:\n{_clip(nxt, 600)}\n" if nxt else "")
                    + f"\nTHE PARAGRAPH TO EXPLAIN (item {k} of {n}):\n{p['text']}\n\n{LANTERN_MATH_PARA_TASK}")
            return _clean_lantern_math(await self._ask(st, "lantern", user, 900, f"{step_prefix} paragraph {i}".strip(), on_delta=stream_cb))
        user = (f"PAPER: {st['paper']['title']}\nTHE PAPER IN ONE LINE: {atlas}\nSECTION: {sec}\n"
                + (f"THE PARAGRAPH BEFORE: {_clip(prev, 700)}\n" if prev else "")
                + f"\nTHE PARAGRAPH TO EXPLAIN (item {k} of {n}):\n{p['text']}\n\n{LANTERN_TASK}")
        return _clean_lantern_math(await self._ask(st, "lantern", user, 520, f"{step_prefix} paragraph {i}".strip(), on_delta=stream_cb))

    async def explain_region(self, sid: str, body: dict) -> dict:
        """Crop & explain an exact user-selected PDF region [x0, y0, x1, y1] on `page` (diagrams, figures, scanned text, equations)."""
        st = self.get(sid)
        if st["status"] != "ready":
            raise ApiError(409, "the paper is not ready yet")
        pdf = self._dir(sid) / "source.pdf"
        if not pdf.is_file():
            raise ApiError(404, "original PDF is not available for region selection")
        try:
            page = int(body.get("page") or 1)
        except (TypeError, ValueError):
            raise ApiError(400, "page must be an integer") from None
        bbox = body.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4:
            raise ApiError(400, "bbox must be [x0, y0, x1, y1]")
        req_id = _s(body.get("req_id"), 48)
        paper = self.paper(sid)
        try:
            reg = await asyncio.to_thread(study_docs.extract_pdf_region, pdf, page, bbox, self._dir(sid) / "assets")
        except webtools.WebError as e:
            raise ApiError(400, str(e)) from None

        # Gather tight surrounding context: same page + adjacent pages + any paragraphs mentioning this Figure/Table!
        same_pg = [p["text"] for p in paper["paras"] if p.get("page") == page and p.get("text")]
        adj_pg = [p["text"] for p in paper["paras"] if p.get("page") in (page - 1, page + 1) and p.get("text")]
        ref_hits: list[str] = []
        cap = reg.get("caption") or ""
        m_ref = re.search(r"\b(Figure|Fig\.?|Table|Algorithm)\s*([\dA-Z]+(?:[.\-–][\dA-Za-z]+)*)", cap, re.I)
        if m_ref:
            num_tok = m_ref.group(2)
            pat = re.compile(rf"\b(?:Fig(?:ure)?\.?|Table|Algorithm)\s*{re.escape(num_tok)}\b", re.I)
            for p in paper["paras"]:
                t = p.get("text") or ""
                if pat.search(t) and t not in ref_hits:
                    ref_hits.append(t)
                    if len(ref_hits) >= 4:
                        break

        atlas = (st["guides"]["atlas"].get("extra") or {}).get("one_line") or _clip(st["paper"]["abstract"], 600)
        best_txt = reg.get("ocr_text") or reg.get("pdf_text") or ""
        if reg.get("ocr_text") and reg.get("pdf_text") and reg["ocr_text"] != reg["pdf_text"]:
            selected_block = (
                f"HIGH-DPI OCR OF SELECTED REGION:\n{_clip(reg['ocr_text'], 1800)}\n\n"
                f"EMBEDDED PDF TEXT IN REGION:\n{_clip(reg['pdf_text'], 1000)}"
            )
        elif best_txt:
            selected_block = f"TEXT / LABELS INSIDE SELECTED REGION:\n{_clip(best_txt, 2200)}"
        else:
            selected_block = "(Visual diagram / figure region with minimal text labels — use caption & surrounding page text.)"

        ctx_parts = []
        if cap:
            ctx_parts.append(f"NEARBY CAPTION: {cap}")
        if ref_hits:
            ctx_parts.append("WHERE THE PAPER DISCUSSES THIS FIGURE/TABLE:\n" + "\n\n".join(_clip(x, 600) for x in ref_hits[:3]))
        if same_pg:
            ctx_parts.append(f"REST OF PAGE {page}:\n" + _clip("\n\n".join(same_pg), 1800))
        elif reg.get("page_text"):
            ctx_parts.append(f"REST OF PAGE {page}:\n" + _clip(reg["page_text"], 1800))
        if adj_pg:
            ctx_parts.append(f"ADJACENT PAGE CONTEXT (p.{page - 1}/p.{page + 1}):\n" + _clip("\n\n".join(adj_pg[:4]), 1000))

        kind = reg["kind"]
        if kind == "figure":
            task = (
                "The reader dragged a spotlight over this FIGURE / DIAGRAM on the original PDF page.\n"
                "Explain it clearly and concretely using the labels/OCR from the diagram, its caption, and how the paper describes it:\n"
                "**What this figure shows** Walk through the actual components, arrows/nodes/axes, and structure shown.\n"
                "**How it works step by step** Trace an example or flow through the diagram in plain English.\n"
                "**Why it matters here** 1–2 crisp sentences tying it to the paper's architecture/claim.\n"
                "Be accurate — never invent labels not present in the OCR/context. Keep it crisp and insightful (under 240 words)."
            )
        elif kind == "equation":
            task = LANTERN_EQUATION_TASK
        else:
            task = (
                "The reader highlighted this exact region on the original PDF page.\n"
                "Ignore any minor OCR typos from old scans and explain what this highlighted passage/box means clearly:\n"
                "1) Plain-English explanation of what it says.\n"
                "**Why it is here** How it fits into this section of the paper.\n"
                "**Key terms / notation** (only if non-obvious terms or symbols appear).\n"
                "Keep it crisp, clear, and under 210 words."
            )

        user = (
            f"PAPER: {st['paper']['title']}\n"
            f"THE PAPER IN ONE LINE: {atlas}\n"
            f"PAGE: {page} (selected {kind})\n\n"
            f"{selected_block}\n\n"
            + "\n\n".join(ctx_parts)
            + f"\n\n{task}"
        )
        stream_cb = (lambda piece: self._emit_ephemeral("study.region_delta", {"id": sid, "req_id": req_id, "delta": piece})) if req_id else None
        text = _clean_lantern_math(await self._ask(st, "lantern", user, 720, f"region p.{page}", on_delta=stream_cb))
        res = {
            "id": new_id("rg"),
            "img": reg["img"],
            "page": page,
            "bbox": reg["bbox"],
            "kind": kind,
            "caption": cap,
            "extracted_text": _clip(best_txt, 1400),
            "text": text,
            "ts": now(),
        }
        self._save_region(sid, res)
        st["guides"]["lantern"]["extra"] = {
            **(st["guides"]["lantern"].get("extra") or {}),
            "explained": len(self._explained(sid)),
            "regions": len(self._regions(sid)),
        }
        self._save(st)
        self._cloud_mirror(st)
        return res

    # ------------------------------------------------------------ batch pack all Lantern for offline .sabha

    def explain_all(self, sid: str) -> dict:
        """Pre-explain all paragraphs/equations/figures so a `.sabha` bundle has complete offline Lantern."""
        st = self.get(sid)
        if st["status"] != "ready":
            raise ApiError(409, "the paper is not ready yet")
        paper = self.paper(sid)
        targets = [p["i"] for p in paper["paras"] if p.get("kind") in ("p", "eq", "fig")]
        cache = self._explained(sid)
        already = sum(1 for i in targets if str(i) in cache)
        total = len(targets)
        existing = self._pack_tasks.get(sid)
        if existing and not existing.done():
            return {"ok": True, "packing": True, "explained": already, "total": total}
        if already >= total:
            st["guides"]["lantern"]["extra"] = {
                **(st["guides"]["lantern"].get("extra") or {}),
                "explained": len(cache),
                "total": total,
                "packing": False,
                "regions": len(self._regions(sid)),
            }
            self._save(st)
            return {"ok": True, "packing": False, "explained": already, "total": total}

        async def _runner() -> None:
            sem = asyncio.Semaphore(6)
            st["guides"]["lantern"]["extra"] = {
                **(st["guides"]["lantern"].get("extra") or {}),
                "explained": len(self._explained(sid)),
                "total": total,
                "packing": True,
                "regions": len(self._regions(sid)),
            }
            self._save(st)
            try:
                await self._wait_model(st, "lantern")

                async def _one(idx: int) -> None:
                    if str(idx) in self._explained(sid):
                        return
                    async with sem:
                        try:
                            await self._explain_one(st, paper, idx, refresh=False, bg=True)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            log.warning("study %s explain_all para %s: %s", sid, idx, e)

                todo = [idx for idx in targets if str(idx) not in self._explained(sid)]
                await asyncio.gather(*(_one(idx) for idx in todo))
            except asyncio.CancelledError:
                raise
            finally:
                self._pack_tasks.pop(sid, None)
                if sid in self.studies:
                    cur = self.studies[sid]
                    cur["guides"]["lantern"]["extra"] = {
                        **(cur["guides"]["lantern"].get("extra") or {}),
                        "explained": len(self._explained(sid)),
                        "total": total,
                        "packing": False,
                        "regions": len(self._regions(sid)),
                    }
                    self._save(cur)
                    self._cloud_mirror(cur)

        t = asyncio.create_task(_runner())
        self._pack_tasks[sid] = t
        return {"ok": True, "packing": True, "explained": already, "total": total}

    def stop_explain_all(self, sid: str) -> dict:
        t = self._pack_tasks.pop(sid, None)
        if t and not t.done():
            t.cancel()
        if sid in self.studies:
            st = self.studies[sid]
            st["guides"]["lantern"]["extra"] = {
                **(st["guides"]["lantern"].get("extra") or {}),
                "packing": False,
                "explained": len(self._explained(sid)),
            }
            self._save(st)
        return {"ok": True, "packing": False}

    def export_bundle(self, sid: str) -> tuple[bytes, str]:
        st = self.get_or_pull(sid)
        try:
            paper = self.paper(sid)
        except ApiError:
            paper = {"sections": [], "paras": []}
        data = build_study_bundle(st, paper, self._explained(sid), self._regions(sid), self._dir(sid))
        fname = safe_bundle_filename((st.get("paper") or {}).get("title") or st.get("title") or sid, sid)
        return data, fname

    # ------------------------------------------------------------ ask a guide anything

    async def ask(self, sid: str, body: dict) -> dict:
        st = self.get(sid)
        guide = body.get("guide") if body.get("guide") in GUIDES else "atlas"
        q = body.get("question") if isinstance(body.get("question"), str) else ""
        if not q.strip():
            raise ApiError(400, "question must be a non-empty string")
        req_id = _s(body.get("req_id"), 48)
        paper = self.paper(sid)
        here = ""
        try:
            i = int(body.get("i"))
            if 0 <= i < len(paper["paras"]):
                here = f"\nTHE PARAGRAPH THE LEARNER IS ON:\n{paper['paras'][i]['text']}\n"
        except (TypeError, ValueError):
            pass
        selection = _s(body.get("selection"), 900)
        if selection:
            here += f"\nEXACT HIGHLIGHTED TEXT THE LEARNER SELECTED:\n\"{selection}\"\n"
        reg_ctx = _s(body.get("region_context"), 1800)
        if reg_ctx:
            here += f"\nSELECTED PDF REGION CONTEXT:\n{reg_ctx}\n"
        stop = body.get("stop") if isinstance(body.get("stop"), dict) else {}
        if stop:
            here += f"\nWHAT YOU WERE SHOWING: {_s(stop.get('title'), 120)}: {_s(stop.get('say'), 700)}\n"
        atlas = st["guides"]["atlas"].get("extra") or {}
        user = (self._header(st) + (f"SUMMARY: {atlas['summary']}\n" if atlas.get("summary") else "")
                + "\nTHE PAPER (shortened):\n\n" + self._body(st, 16000) + "\n\n=== END OF THE PAPER ===\n" + here
                + f"\nTHE LEARNER ASKS: {q.strip()[:1200]}\n\n{ASK_TASK}")
        on_delta = (lambda piece: self._emit_ephemeral("study.ask_delta", {"id": sid, "req_id": req_id, "guide": guide, "delta": piece})) if req_id else None
        return {"guide": guide, "answer": _clean_lantern_math(await self._ask(st, guide, user, 720, "ask", on_delta=on_delta))}

    # ------------------------------------------------------------ offline export (Markdown + standalone HTML)

    def render_markdown(self, sid: str) -> str:
        st = self.get_or_pull(sid)
        try:
            paper = self.paper(sid)
        except ApiError:
            paper = {"sections": [], "paras": []}
        return study_export.render_markdown(st, paper, self._explained(sid), NAMES, ROLES)

    def render_html(self, sid: str) -> str:
        st = self.get_or_pull(sid)
        try:
            paper = self.paper(sid)
        except ApiError:
            paper = {"sections": [], "paras": []}
        return study_export.render_html(st, paper, self._explained(sid), self._dir(sid) / "assets", NAMES, ROLES)

    # ------------------------------------------------------------ mock guides (demo, no GPU)

    async def _mock(self, st: dict, guide: str, step: str, user: str) -> str:
        await asyncio.sleep(0.2)
        rng = random.Random(f"{st['id']}{guide}{step}")
        paper = self.paper(st["id"])
        sents = [s for p in paper["paras"] if p["kind"] == "p" for _, _, s in _sentences(p["text"]) if 50 < len(s) < 260]
        nums = [s for s in sents if re.search(r"\d", s)]
        pick = lambda pool, k: rng.sample(pool, min(k, len(pool))) if pool else []  # noqa: E731
        if step == "overview":
            stops = [{"title": f"Part {n + 1}", "quote": s.strip(), "say": "This line carries one of the paper's main points."}
                     for n, s in enumerate(sorted(pick(sents, 6), key=sents.index))]
            return json.dumps({"one_line": f"A paper about {st['paper']['title'][:80]}.", "summary": " ".join(pick(sents, 3)),
                               "stops": stops, "takeaways": ["The idea.", "The test.", "The result."],
                               "questions": ["Does it hold on other data?"]})
        if step == "values":
            text = user.split("THIS PART OF THE PAPER:", 1)[-1]
            vals = []
            for s in [x for _, _, x in _sentences(text) if re.search(r"\d", x)][:3]:
                vals.append({"value": first_number(s), "what": "a number in this part", "compare": "", "quote": s.strip()})
            return json.dumps({"values": vals})
        if step == "pick":
            return json.dumps({"headline": "The numbers back the main claim.", "caveat": "One setup only.",
                               "stops": [{"n": n, "title": f"Result {n}", "why": "It shows the method works."} for n in (1, 2, 3)]})
        if step == "queries":
            return json.dumps({"queries": [" ".join(webtools.keywords(st["paper"]["title"], 3))]})
        if step == "ideas":
            return json.dumps({"ideas": [{"title": "Try it at a larger scale", "idea": "Run the same method on a bigger model.",
                                          "why": "Scale often helps.", "try": "One run at twice the size.",
                                          "builds_on": (pick(sents, 1) or [""])[0]}],
                               "workarounds": [{"limit": "Small test set", "fix": "Add a second benchmark."}],
                               "papers": [{"n": 1, "why": "Close follow-up."}]})
        if step.startswith("paragraph"):
            return "**In plain words** This paragraph says what the authors do here.\n\n**Why it is here** It moves the argument on."
        return "From the paper: " + ((pick(nums or sents, 1) or ["it does not say."])[0])


# ---------------------------------------------------------------- routes


def add_routes(router, hub_of, body_of) -> None:
    def mgr(request) -> StudyManager:
        return hub_of(request).study

    async def list_(request):
        m = mgr(request)
        if m._remote_ts == 0 and m._sync_token() and not getattr(m.hub.cfg, "demo", False):
            await asyncio.to_thread(m.refresh_cloud, False)
        return web.json_response({"studies": m.list(), "cloud": m._cloud_status()})

    async def sync_(request):
        m = mgr(request)
        cl = await asyncio.to_thread(m.refresh_cloud, True)
        return web.json_response({"studies": m.list(), "cloud": cl})

    async def create(request):
        return web.json_response(mgr(request).create(await body_of(request)))

    async def upload(request):
        m = mgr(request)
        ctype = (request.content_type or "").lower()
        filename = request.query.get("filename") or ""
        question = request.query.get("question") or ""
        guides = None
        data = b""
        if "multipart/" in ctype:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                pname = part.name or ""
                if pname == "file":
                    filename = part.filename or filename or "document.pdf"
                    chunks = []
                    total = 0
                    while True:
                        ch = await part.read_chunk(65536)
                        if not ch:
                            break
                        total += len(ch)
                        if total > study_docs.MAX_UPLOAD_BYTES:
                            raise ApiError(413, f"file is too large (max {study_docs.MAX_UPLOAD_BYTES // (2**20)} MB)")
                        chunks.append(ch)
                    data = b"".join(chunks)
                elif pname == "question":
                    question = (await part.text()).strip()
                elif pname == "guides":
                    raw_g = (await part.text()).strip()
                    try:
                        parsed = json.loads(raw_g)
                        if isinstance(parsed, list):
                            guides = parsed
                    except ValueError:
                        guides = [x.strip() for x in raw_g.split(",") if x.strip()]
        else:
            data = await request.read()
            if not filename:
                filename = "document.pdf" if data[:5] == b"%PDF-" else "document.txt"
        st = await m.create_from_upload(filename, data, question=question, guides=guides)
        return web.json_response(st)

    async def get_(request):
        return web.json_response(await asyncio.to_thread(mgr(request).get_or_pull, request.match_info["id"]))

    async def paper(request):
        m = mgr(request)
        sid = request.match_info["id"]
        await asyncio.to_thread(m.get_or_pull, sid)
        p = m.paper(sid)
        has_pdf = bool(p.get("has_pdf")) or (m._dir(sid) / "source.pdf").is_file()
        return web.json_response({
            "sections": p["sections"],
            "paras": p["paras"],
            "explains": m._explained(sid),
            "regions": m._regions(sid),
            "has_pdf": has_pdf,
            "page_count": int(p.get("page_count") or 0),
            "page_sizes": p.get("page_sizes") or [],
            "source_kind": p.get("source_kind") or "",
            "filename": p.get("filename") or "",
            "n_figures": int(p.get("n_figures") or sum(1 for x in p["paras"] if x.get("kind") == "fig")),
            "n_equations": int(p.get("n_equations") or sum(1 for x in p["paras"] if x.get("kind") == "eq")),
        })

    async def asset(request):
        m = mgr(request)
        sid = request.match_info["id"]
        name = request.match_info["name"]
        if not study_docs.ASSET_NAME_RE.fullmatch(name):
            raise ApiError(400, "invalid asset name")
        await asyncio.to_thread(m.get_or_pull, sid)
        root = m._dir(sid) / "assets"
        target = root / name
        if not inside(root, target) or not target.is_file():
            raise ApiError(404, "asset not found")
        return web.FileResponse(target, headers={
            "Content-Type": study_docs.mime_for_asset(name),
            "Cache-Control": "public, max-age=3600",
        })

    async def original(request):
        m = mgr(request)
        sid = request.match_info["id"]
        st = await asyncio.to_thread(m.get_or_pull, sid)
        pdf = m._dir(sid) / "source.pdf"
        if not pdf.is_file():
            raise ApiError(404, "original PDF is not available for this study")
        safe = re.sub(r"[^A-Za-z0-9._\-]+", "_", st.get("filename") or st.get("title") or sid).strip("_") or sid
        if not safe.lower().endswith(".pdf"):
            safe += ".pdf"
        disp = "attachment" if request.query.get("download") == "1" else "inline"
        return web.FileResponse(pdf, headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": f'{disp}; filename="{safe}"',
            "Cache-Control": "public, max-age=3600",
        })

    page_sem = asyncio.Semaphore(4)

    async def _serve_page(request, ext: str):
        m = mgr(request)
        sid = request.match_info["id"]
        try:
            n = int(request.match_info["n"])
        except ValueError:
            raise ApiError(400, "page number must be an integer") from None
        await asyncio.to_thread(m.get_or_pull, sid)
        pdf = m._dir(sid) / "source.pdf"
        if not pdf.is_file():
            raise ApiError(404, "original PDF is not available for this study")
        out_path = m._dir(sid) / "pages" / f"page_{n}.{ext}"
        if not out_path.is_file():
            async with page_sem:
                try:
                    rendered = await asyncio.to_thread(study_docs.render_pdf_page, pdf, n, out_path)
                except webtools.WebError as e:
                    raise ApiError(404 if "out of range" in str(e) else 501, str(e)) from None
        else:
            rendered = out_path
        ctype = "image/jpeg" if ext == "jpg" else "image/png"
        return web.FileResponse(rendered, headers={
            "Content-Type": ctype,
            "Cache-Control": "public, max-age=86400",
        })

    async def page_png(request):
        return await _serve_page(request, "png")

    async def page_jpg(request):
        return await _serve_page(request, "jpg")

    async def save_(request):
        return web.json_response(await asyncio.to_thread(mgr(request).save_now, request.match_info["id"]))

    async def export_md(request):
        m = mgr(request)
        sid = request.match_info["id"]
        st = await asyncio.to_thread(m.get_or_pull, sid)
        md = await asyncio.to_thread(m.render_markdown, sid)
        safe = re.sub(r"[^A-Za-z0-9._\-]+", "_", st.get("title") or sid).strip("_") or sid
        headers = {"Cache-Control": "no-cache"}
        if request.query.get("download") == "1":
            headers["Content-Disposition"] = f'attachment; filename="{safe}-study.md"'
        return web.Response(text=md, content_type="text/markdown", charset="utf-8", headers=headers)

    async def export_html(request):
        m = mgr(request)
        sid = request.match_info["id"]
        st = await asyncio.to_thread(m.get_or_pull, sid)
        doc = await asyncio.to_thread(m.render_html, sid)
        safe = re.sub(r"[^A-Za-z0-9._\-]+", "_", st.get("title") or sid).strip("_") or sid
        headers = {"Cache-Control": "no-cache"}
        if request.query.get("download") == "1":
            headers["Content-Disposition"] = f'attachment; filename="{safe}-study.html"'
        return web.Response(text=doc, content_type="text/html", charset="utf-8", headers=headers)

    async def explain(request):
        return web.json_response(await mgr(request).explain(request.match_info["id"], await body_of(request)))

    async def explain_region(request):
        return web.json_response(await mgr(request).explain_region(request.match_info["id"], await body_of(request)))

    async def explain_all(request):
        return web.json_response(mgr(request).explain_all(request.match_info["id"]))

    async def stop_explain_all(request):
        return web.json_response(mgr(request).stop_explain_all(request.match_info["id"]))

    async def export_sabha(request):
        m = mgr(request)
        sid = request.match_info["id"]
        data, fname = await asyncio.to_thread(m.export_bundle, sid)
        return web.Response(
            body=data,
            content_type=MIME_SABHA,
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Cache-Control": "no-cache",
            },
        )

    async def ask(request):
        return web.json_response(await mgr(request).ask(request.match_info["id"], await body_of(request)))

    async def run(request):
        return web.json_response(mgr(request).run_guide(request.match_info["id"], request.match_info["g"]))

    async def stop(request):
        return web.json_response(await mgr(request).stop(request.match_info["id"]))

    async def delete(request):
        await mgr(request).delete(request.match_info["id"])
        return web.json_response({"ok": True})

    router.add_get("/api/studies", list_)
    router.add_post("/api/studies/sync", sync_)
    router.add_post("/api/studies/upload", upload)
    router.add_post("/api/studies", create)
    router.add_get("/api/studies/{id}", get_)
    router.add_get("/api/studies/{id}/paper", paper)
    router.add_get("/api/studies/{id}/asset/{name}", asset)
    router.add_get("/api/studies/{id}/original", original)
    router.add_get("/api/studies/{id}/page/{n}.png", page_png)
    router.add_get("/api/studies/{id}/page/{n}.jpg", page_jpg)
    router.add_post("/api/studies/{id}/save", save_)
    router.add_get("/api/studies/{id}/export.md", export_md)
    router.add_get("/api/studies/{id}/export.html", export_html)
    router.add_get("/api/studies/{id}/export.sabha", export_sabha)
    router.add_post("/api/studies/{id}/explain", explain)
    router.add_post("/api/studies/{id}/explain_region", explain_region)
    router.add_post("/api/studies/{id}/explain_all", explain_all)
    router.add_post("/api/studies/{id}/explain_all/stop", stop_explain_all)
    router.add_post("/api/studies/{id}/ask", ask)
    router.add_post("/api/studies/{id}/guides/{g}/run", run)
    router.add_post("/api/studies/{id}/stop", stop)
    router.add_delete("/api/studies/{id}", delete)
