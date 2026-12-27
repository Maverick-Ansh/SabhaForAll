"""Holistic document & paper ingestion for Sabha Study (Council).

Supports ANY research paper or document — not just arXiv:
  - Uploaded or local PDFs (layout-aware multi-column text, smart vector+raster figure
    extraction, running header/footer stripping, per-paragraph page & normalized bbox,
    plus cached high-DPI original page rendering via PyMuPDF with graceful pypdf fallback)
  - arXiv IDs / URLs (HTML with LaTeX math + extracted figures + cached original PDF)
  - Direct PDF URLs (OpenReview, ACL, NeurIPS, bioRxiv, whitepapers, etc.)
  - Any web article / research blog URL (HTML with headings, math, tables, & figures)
  - DOCX (Word docs with headings, tables, & embedded media figures)
  - PPTX (Slide decks with slide headings, bullets, & embedded figures)
  - LaTeX (.tex), Markdown (.md), HTML (.html), and plain text (.txt)
"""

from __future__ import annotations

import base64
import html as html_lib
import io
import logging
import os
import re
import shutil
import statistics
import unicodedata
import urllib.parse
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from . import webtools
from .util import atomic_write_bytes

log = logging.getLogger("sabha.study_docs")

SUPPORTED_EXTS = frozenset({".pdf", ".docx", ".pptx", ".md", ".markdown", ".txt", ".html", ".htm", ".tex"})
MAX_UPLOAD_BYTES = 50 * 2**20   # 50 MB max upload per document
MAX_FIGURES = 36                # cap extracted figures per document so huge books stay fast
MAX_EQUATIONS = 48              # cap cropped display equations per PDF
MAX_PARAS = 460
ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")

_EQ_TAG_RE = re.compile(r"^\(\d{1,3}(?:\.\d{1,2})?[a-z]?\)$")
_MATH_FONT_RE = re.compile(r"(?:CMMI|CMSY|CMEX|MSBM|MSAM|EUFM|EUSM|LMMath|STIX|CambriaMath|Math|Symbol|MTMI|MTSY)", re.I)
_CMR_FONT_RE = re.compile(r"(?:^|\+)CMR\d", re.I)

_LIGATURE_TRANS = str.maketrans({
    "\x1b": "ff", "\x1c": "fi", "\x1d": "fl", "\x1e": "ffi", "\x1f": "ffl",
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
    "\r": "", "\xa0": " ", "\u200b": "", "\ufe00": "", "\ufe01": "",
})

_UNICODE_TO_TEX = {
    "α": r"\alpha ", "β": r"\beta ", "γ": r"\gamma ", "δ": r"\delta ", "ε": r"\epsilon ",
    "ϵ": r"\varepsilon ", "ζ": r"\zeta ", "η": r"\eta ", "θ": r"\theta ", "ϑ": r"\vartheta ",
    "ι": r"\iota ", "κ": r"\kappa ", "λ": r"\lambda ", "μ": r"\mu ", "µ": r"\mu ", "ν": r"\nu ",
    "ξ": r"\xi ", "π": r"\pi ", "ρ": r"\rho ", "σ": r"\sigma ", "τ": r"\tau ",
    "υ": r"\upsilon ", "φ": r"\varphi ", "ϕ": r"\phi ", "χ": r"\chi ", "ψ": r"\psi ", "ω": r"\omega ",
    "Γ": r"\Gamma ", "Δ": r"\Delta ", "∆": r"\Delta ", "Θ": r"\Theta ", "Λ": r"\Lambda ", "Ξ": r"\Xi ",
    "Π": r"\Pi ", "Σ": r"\Sigma ", "Φ": r"\Phi ", "Ψ": r"\Psi ", "Ω": r"\Omega ", "Ω": r"\Omega ",
    "ℝ": r"\mathbb{R}", "𝔼": r"\mathbb{E}", "ℤ": r"\mathbb{Z}", "ℕ": r"\mathbb{N}",
    "ℂ": r"\mathbb{C}", "ℚ": r"\mathbb{Q}", "ℙ": r"\mathbb{P}",
    "≤": r"\le ", "≥": r"\ge ", "≠": r"\neq ", "≈": r"\approx ", "≡": r"\equiv ",
    "≃": r"\simeq ", "≅": r"\cong ", "≪": r"\ll ", "≫": r"\gg ",
    "∈": r"\in ", "∉": r"\notin ", "⊂": r"\subset ", "⊆": r"\subseteq ", "∪": r"\cup ", "∩": r"\cap ",
    "·": r"\cdot ", "∙": r"\cdot ", "×": r"\times ", "±": r"\pm ", "∓": r"\mp ", "÷": r"\div ",
    "→": r"\to ", "←": r"\leftarrow ", "↔": r"\leftrightarrow ",
    "⇒": r"\Rightarrow ", "⇐": r"\Leftarrow ", "⇔": r"\Leftrightarrow ", "↦": r"\mapsto ",
    "∞": r"\infty ", "∇": r"\nabla ", "∂": r"\partial ", "∀": r"\forall ", "∃": r"\exists ",
    "∑": r"\sum ", "∏": r"\prod ", "∫": r"\int ", "∥": r"\| ", "⊥": r"\perp ", "⊤": r"\top ",
    "∼": r"\sim ", "∝": r"\propto ", "∘": r"\circ ", "◦": r"\circ ", "⊗": r"\otimes ", "⊕": r"\oplus ",
    "⊙": r"\odot ", "−": "-", "∗": "*", "′": "'", "″": "''",
    "¬": r"\neg ", "∧": r"\wedge ", "∨": r"\vee ", "⋯": r"\cdots ",
    "⟨": r"\langle ", "⟩": r"\rangle ", "⌊": r"\lfloor ", "⌋": r"\rfloor ",
    "⌈": r"\lceil ", "⌉": r"\rceil ", "ℓ": r"\ell ", "∅": r"\emptyset ", "△": r"\triangle ",
}
_MATH_SYM_SET = frozenset(_UNICODE_TO_TEX.keys()) | frozenset("=<>|√")
_ACCENT_PREFIX = {"¯": "bar", "ˆ": "hat", "˜": "tilde", "˙": "dot", "¨": "ddot", "ˇ": "check", "´": "acute"}
_ACCENT_COMB = {
    "\u0304": "bar", "\u0302": "hat", "\u0303": "tilde",
    "\u0307": "dot", "\u0308": "ddot", "\u030c": "check", "\u20d7": "vec",
}
_ACCENT_CHARS = frozenset(_ACCENT_PREFIX.keys()) | frozenset(_ACCENT_COMB.keys())
_MATH_OP_WORDS = frozenset((
    "log", "exp", "sin", "cos", "tan", "min", "max", "arg", "det", "dim",
    "lim", "inf", "sup", "Pr", "gcd", "ker", "deg", "hom", "ln",
))
_NAKED_TEX_RE = re.compile(
    r"\\frac\{[^{}]*\}\{[^{}]*\}|"
    r"\\(?:alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|vartheta|iota|kappa|lambda|mu|nu|xi|pi|rho|"
    r"sigma|tau|upsilon|varphi|phi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Phi|Psi|Omega|"
    r"mathcal|mathbb|mathrm|mathbf|boldsymbol|mathfrak|bar|hat|tilde|dot|ddot|check|vec|acute|sqrt|"
    r"times|cdot|approx|equiv|simeq|cong|le|ge|neq|ll|gg|sim|in|notin|to|leftarrow|leftrightarrow|"
    r"Rightarrow|Leftarrow|Leftrightarrow|mapsto|sum|prod|int|nabla|partial|infty|forall|exists|ell|"
    r"top|perp|otimes|oplus|odot|circ|propto|langle|rangle|lfloor|rfloor|lceil|rceil|subset|subseteq|"
    r"cup|cap|pm|mp|div|neg|wedge|vee|ldots|cdots|emptyset|triangle)\b(?:\{[^{}]*\})?"
)

_CAPTION_RE = re.compile(
    r"^\s*(?:Fig(?:ure|\.)?|Scheme|Chart|Diagram|Plate|Exhibit)\s*(\d+[A-Za-z]?)\s*(?:[:.\-–—]|\s|$)",
    re.I,
)
_TABLE_CAP_RE = re.compile(r"^\s*Table\s*(\d+[A-Za-z]?)\s*[:.\-–—]", re.I)
_DROP_SEC_RE = webtools.DROP_SECTION
_NUM_HEAD_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,2})\.?\s+([A-Z][^\n]{2,90})$")
_NAMED_HEAD_RE = re.compile(
    r"^(?:Abstract|Introduction|Related Works?|Background|Preliminaries|Problem Statement|"
    r"Methods?|Methodology|Approach|Architecture|System Design|Implementation|"
    r"Experiments?|Experimental Setup|Evaluation|Results|Analysis|Ablation(?: Study)?|"
    r"Discussion|Limitations?|Future Work|Conclusions?|Summary|References|Bibliography|"
    r"Acknowledge?ments?|Appendix(?:\s+[A-Z0-9][^\n]{0,40})?)$",
    re.I,
)
_IMG_EXT_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}


def mime_for_asset(name: str) -> str:
    return _IMG_EXT_MIME.get(Path(name).suffix.lower(), "application/octet-stream")


def _fix_ligatures(t: str) -> str:
    t = t.translate(_LIGATURE_TRANS)
    # Strip stray non-printable control chars (except \n, \t) left by legacy Type-1 PDF encodings
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x7f]", "", t)


def _clean_text(t: str) -> str:
    t = _fix_ligatures(t)
    t = re.sub(r"[ \t\f]+", " ", t)
    t = re.sub(r" ?\n ?", "\n", t)
    # De-hyphenate soft line breaks common in two-column PDFs (e.g., "co-\nvariance" -> "covariance"),
    # while keeping coordinated phrases like "storage-\nand compute-bound".
    t = re.sub(
        r"([A-Za-z]{2,})-\n(?!(?:and|or|nor|to|of|in|for|with|as|at|by|on|from)\b)([a-z]{2,})",
        r"\1\2",
        t,
    )
    return t.strip()


def _is_unicode_math_alnum(ch: str) -> bool:
    o = ord(ch)
    return 0x1D400 <= o <= 0x1D7FF


def _unicode_math_alnum_to_tex(ch: str) -> str:
    base = unicodedata.normalize("NFKC", ch)
    name = unicodedata.name(ch, "")
    if len(base) == 1 and base in _UNICODE_TO_TEX:
        base_tex = _UNICODE_TO_TEX[base].strip()
        return f"\\boldsymbol{{{base_tex}}}" if "BOLD" in name else (base_tex + " ")
    if "DOUBLE-STRUCK" in name:
        return f"\\mathbb{{{base}}}"
    if "SCRIPT" in name:
        return f"\\mathcal{{{base}}}"
    if "FRAKTUR" in name:
        return f"\\mathfrak{{{base}}}"
    if "BOLD" in name:
        return f"\\mathbf{{{base}}}"
    return base


def _span_is_math(font: str, text: str) -> bool:
    if _MATH_FONT_RE.search(font):
        return True
    for ch in text:
        if ch in _UNICODE_TO_TEX or ch == "√" or ch in _ACCENT_CHARS or _is_unicode_math_alnum(ch):
            return True
    return False


def _tex_escape_math(text: str, font: str) -> str:
    """Translate a single PDF math span into clean KaTeX LaTeX."""
    s = _fix_ligatures(text)
    f_up = font.upper()
    is_msbm = "MSBM" in f_up
    is_cmsy = "CMSY" in f_up
    # Multi-letter upright words in CMR (e.g. "serial", "step", "LLM", "float", "log")
    if _CMR_FONT_RE.search(font) and not is_msbm and not is_cmsy and re.fullmatch(r"\s*[A-Za-z]{2,12}\s*", s):
        w = s.strip()
        return f"\\{w} " if w in _MATH_OP_WORDS else f"\\mathrm{{{w}}}"
    out: list[str] = []
    for ch in s:
        if is_msbm and "A" <= ch <= "Z":
            out.append(f"\\mathbb{{{ch}}}")
        elif is_cmsy and "A" <= ch <= "Z":
            out.append(f"\\mathcal{{{ch}}}")
        elif _is_unicode_math_alnum(ch):
            out.append(_unicode_math_alnum_to_tex(ch))
        elif ch in _UNICODE_TO_TEX:
            out.append(_UNICODE_TO_TEX[ch])
        elif ch == "{":
            out.append(r"\{")
        elif ch == "}":
            out.append(r"\}")
        elif ch == "$":
            out.append(r"\$")
        elif ch == "%":
            out.append(r"\%")
        elif ch == "#":
            out.append(r"\#")
        elif ch == "&":
            out.append(r"\&")
        elif ch == "\\":
            out.append(r"\backslash ")
        elif ch == "…":
            out.append(r"\ldots ")
        elif ch == "•":
            out.append(r"\bullet ")
        else:
            out.append(ch)
    return "".join(out)


_TEX_ATOM = r"(?:\\(?:mathbf|mathcal|mathbb|mathrm|boldsymbol|mathfrak|bar|hat|tilde|dot|ddot|check|vec)\{[^{}]+\}|\\[A-Za-z]+|[A-Za-z0-9])"


def _balance_tex_braces(tex: str) -> str:
    """Guarantee every unescaped `{` and `}` inside a KaTeX expression is balanced."""
    out: list[str] = []
    depth = 0
    i = 0
    n = len(tex)
    while i < n:
        ch = tex[i]
        if ch == "\\" and i + 1 < n:
            out.append(tex[i:i + 2])
            i += 2
            continue
        if ch == "{":
            depth += 1
            out.append(ch)
        elif ch == "}":
            if depth > 0:
                depth -= 1
                out.append(ch)
            else:
                out.append(r"\}")
        else:
            out.append(ch)
        i += 1
    if depth > 0:
        out.append("}" * depth)
    return "".join(out)


def _fold_math_tex(tex: str) -> str:
    """Fold PDF spacing/combining accents, negated relations, square roots, and brace imbalances."""
    if not tex:
        return ""
    # 0. Combining long solidus overlay `\u0338` (e.g. `̸ =` -> `\neq`, `̸ \in` -> `\notin`)
    if "\u0338" in tex:
        tex = re.sub(r"\u0338\s*=|=\s*\u0338", r" \\neq ", tex)
        tex = re.sub(r"\u0338\s*\\in\b|\\in\s*\u0338", r" \\notin ", tex)
        tex = re.sub(r"\u0338\s*\\(equiv|subset|subseteq|sim|approx)\b", r" \\not\\\1 ", tex)
        tex = tex.replace("\u0338", "")
    # 1. Combining accent marks after a token (e.g. \theta\u0304 -> \bar{\theta})
    for mark, cmd in _ACCENT_COMB.items():
        if mark in tex:
            tex = re.sub(
                rf"({_TEX_ATOM})\s*{re.escape(mark)}",
                lambda m, c=cmd: f"\\{c}{{{m.group(1).strip()}}}",
                tex,
            )
            tex = tex.replace(mark, "")
    # 2. Prefix spacing accents before a token (e.g. ¯\theta -> \bar{\theta}, ˆz -> \hat{z})
    for glyph, cmd in _ACCENT_PREFIX.items():
        if glyph in tex:
            tex = re.sub(
                rf"{re.escape(glyph)}\s*({_TEX_ATOM})",
                lambda m, c=cmd: f"\\{c}{{{m.group(1).strip()}}}",
                tex,
            )
            tex = tex.replace(glyph, "")
    # 3. Square roots (e.g. √\bar{\alpha}_t -> \sqrt{\bar{\alpha}_t}, √1 - \bar{\alpha}_t -> \sqrt{1 - \bar{\alpha}_t})
    if "√" in tex:
        tex = re.sub(r"√\s*\(([^()]+)\)", lambda m: f"\\sqrt{{{m.group(1).strip()}}}", tex)
        tex = re.sub(
            rf"√\s*(\d+\s*[+-]\s*{_TEX_ATOM}(?:_\{{\S+?\}}|_[A-Za-z0-9]|\^\{{[^{{}}]+\}}|\^[A-Za-z0-9])*)",
            lambda m: f"\\sqrt{{{m.group(1).strip()}}}",
            tex,
        )
        tex = re.sub(
            rf"√\s*({_TEX_ATOM}(?:_\{{[^{{}}]+\}}|_[A-Za-z0-9]|\^\{{[^{{}}]+\}}|\^[A-Za-z0-9])*)",
            lambda m: f"\\sqrt{{{m.group(1).strip()}}}",
            tex,
        )
        tex = tex.replace("√", r"\sqrt{}")
    # 4. Collapse consecutive subscripts/superscripts (e.g. `_{t}_{-}_{1}` -> `_{t-1}` — avoids KaTeX double-script error)
    while re.search(r"_\{([^{}]*)\}\s*_\{([^{}]*)\}", tex):
        tex = re.sub(r"_\{([^{}]*)\}\s*_\{([^{}]*)\}", r"_{\1\2}", tex)
    while re.search(r"\^\{([^{}]*)\}\s*\^\{([^{}]*)\}", tex):
        tex = re.sub(r"\^\{([^{}]*)\}\s*\^\{([^{}]*)\}", r"^{\1\2}", tex)
    # 5. Clean whitespace, balance braces, strip trailing lone backslash
    tex = re.sub(r"\s+", " ", tex).strip()
    tex = _balance_tex_braces(tex)
    while tex.endswith("\\") and not tex.endswith("\\\\"):
        tex = tex[:-1].rstrip()
    return tex


def _sanitize_para_math(text: str) -> str:
    """Enforce clean, KaTeX-safe inline math invariants on every extracted paragraph."""
    if not text:
        return text
    t = text
    # 1. Keep BibTeX alpha citations like [RWC$^{+}$19] as plain text [RWC+19]
    t = re.sub(r"\[([A-Z]{2,6})\$\^\{\+\}\$(\d{2}[a-z]?)\]", r"[\1+\2]", t)
    # 2. Merge detached negative/positive exponent digit like ($x$)$^{-}$1 -> ($x$)$^{-1}$
    t = re.sub(r"\$\^\{([+-])\}\$\s*(\d+)", r"$^{\1\2}$", t)
    # 3. Absorb touching left/right digits & single variables across `$` boundaries (2 passes)
    for _ in range(2):
        # Left absorb: 3$\times$ -> $3 \times$, x$_{0}$ -> $x_{0}$, 10$^{-4}$ -> $10^{-4}$
        t = re.sub(
            r"(?<![A-Za-z0-9\\$])(\d+(?:\.\d+)?|[A-Za-z])\$([_\^])",
            r"$\1\2",
            t,
        )
        t = re.sub(
            r"(?<![A-Za-z0-9\\$])(\d+(?:\.\d+)?|[A-Za-z])\$(\\(?:times|cdot|pm|mp|div|le|ge|neq|approx|equiv|sim|in|notin|to|leftarrow|mapsto|subset|subseteq)\b|[=<>])",
            r"$\1 \2",
            t,
        )
        # Right absorb: \times$3 -> \times 3$, \equiv$0 -> \equiv 0$, \approx$10-100 -> \approx 10-100$
        t = re.sub(
            r"(\\(?:times|cdot|pm|mp|div|le|ge|neq|approx|equiv|sim|in|notin|to|leftarrow|mapsto|subset|subseteq)|[=<>+\-,])\$\s*(\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?)(?![A-Za-z])",
            r"\1 \2$",
            t,
        )
        # Right absorb short math tuple after open paren inside math: \mathcal{N}($0, I) -> \mathcal{N}(0, I)$
        t = re.sub(
            r"\(\$\s*([0-9A-Za-z](?:[\s,;0-9A-Za-z+\-*/|]{0,16}))\)",
            lambda m: f"({m.group(1).strip()})$" if not re.search(r"[A-Za-z]{3,}", m.group(1)) else m.group(0),
            t,
        )
        # Merge adjacent inline math spans separated only by short math connectors
        t = re.sub(
            r"\$([^$\n]+?)\$(\s*(?:[=<>+\-*/|,;:]|\(|\))\s*)\$([^$\n]+?)\$",
            r"$\1\2\3$",
            t,
        )
        t = re.sub(r"\$([^$\n]+?)\$\$([^$\n]+?)\$", r"$\1 \2$", t)
        # Absorb opening `(` immediately before `$` when the math span contains an unmatched `)` (e.g. `($A)^{-1}$` -> `$(A)^{-1}$`)
        t = re.sub(
            r"\(\$([^$\n]+?)\$",
            lambda m: f"$({m.group(1)}$" if m.group(1).count(")") > m.group(1).count("(") else m.group(0),
            t,
        )

    # 4. Walk math spans (`$$...$$`, `\[...\]`, `\(...\)`, `$...$`) vs prose chunks:
    #    sanitize inside math, catch leaked accents/TeX outside (never inject `$` inside `\[...\]`/`\(...\)`!)
    pieces: list[tuple[str, str]] = []  # (kind: 'prose'|'inline'|'display'|'bracket'|'paren', body)
    i = 0
    n = len(t)
    buf: list[str] = []
    while i < n:
        if t[i] == "\\" and i + 1 < n and t[i + 1] in ("[", "("):
            close = "\\]" if t[i + 1] == "[" else "\\)"
            j = t.find(close, i + 2)
            if j != -1:
                if buf:
                    pieces.append(("prose", "".join(buf)))
                    buf = []
                pieces.append(("bracket" if close == "\\]" else "paren", t[i + 2:j]))
                i = j + 2
                continue
        if t[i] == "$" and (i == 0 or t[i - 1] != "\\"):
            if i + 1 < n and t[i + 1] == "$":
                j = t.find("$$", i + 2)
                if j != -1:
                    if buf:
                        pieces.append(("prose", "".join(buf)))
                        buf = []
                    pieces.append(("display", t[i + 2:j]))
                    i = j + 2
                    continue
            j = i + 1
            while j < n:
                if t[j] == "$" and t[j - 1] != "\\":
                    break
                if t[j] == "\n":
                    j = n
                    break
                j += 1
            if j < n and t[j] == "$":
                inner = t[i + 1:j]
                plain_inner = re.sub(r"\\(?:text|mathrm|mathbf|mathcal|mathbb|operatorname)\{[^{}]*\}", " ", inner)
                plain_inner = re.sub(r"\\[A-Za-z]+", " ", plain_inner)
                looks_prose = bool(re.search(r"(?:^|[\s,;:(])[A-Za-z]{3,}(?:[\s,;:-]+[A-Za-z]{3,}){3,}", plain_inner))
                looks_currency = bool(re.match(r"^\d[\d,.]*[KMBkmb]?\s+[A-Za-z]{2,}", inner) and not re.search(r"[\\_^=<>+\-*/|{}]", inner))
                if inner.strip() and not looks_prose and not looks_currency:
                    if buf:
                        pieces.append(("prose", "".join(buf)))
                        buf = []
                    pieces.append(("inline", inner))
                    i = j + 1
                    continue
        buf.append(t[i])
        i += 1
    if buf:
        pieces.append(("prose", "".join(buf)))

    out_parts: list[str] = []
    for kind, chunk in pieces:
        if kind in ("display", "bracket", "paren"):
            # Strip any accidental nested unescaped `$` inside literal printed LaTeX (e.g. CoT transcripts)
            cleaned_c = re.sub(r"(?<!\\)\$", "", chunk)
            cleaned_c = re.sub(r"\\\s+(frac|sqrt|left|right|lambda|sum|prod|int|partial|cdot|times|neq|le|ge|approx|ldots|cdots)\b", r"\\\1", cleaned_c)
            body = _fold_math_tex(cleaned_c)
            if not body:
                continue
            if kind == "display":
                out_parts.append(f"$${body}$$")
            elif kind == "bracket":
                out_parts.append(f"\\[{body}\\]")
            else:
                out_parts.append(f"\\({body}\\)")
        elif kind == "inline":
            body = _fold_math_tex(chunk)
            if not body:
                continue
            # Trim unmatched outer parens outside `$...$` delimiters
            lead_out, trail_out = "", ""
            while body.startswith(")") and body.count(")") > body.count("("):
                lead_out += ")"
                body = body[1:].lstrip()
            while body.startswith("(") and body.count("(") > body.count(")"):
                lead_out += "("
                body = body[1:].lstrip()
            while body.endswith("(") and body.count("(") > body.count(")"):
                trail_out = "(" + trail_out
                body = body[:-1].rstrip()
            while body.endswith(")") and body.count(")") > body.count("("):
                trail_out = ")" + trail_out
                body = body[:-1].rstrip()
            if body:
                out_parts.append(f"{lead_out}${body}${trail_out}")
            else:
                out_parts.append(lead_out + trail_out)
        else:
            p = chunk
            if "\u0338" in p:
                p = re.sub(r"\u0338\s*=|=\s*\u0338", r" $\\neq$ ", p)
                p = p.replace("\u0338", "")
            # Fold any leaked accent + letter/macro outside math into crisp inline KaTeX
            for glyph, cmd in _ACCENT_PREFIX.items():
                if glyph in p:
                    p = re.sub(
                        rf"{re.escape(glyph)}\s*({_TEX_ATOM})",
                        lambda m, c=cmd: f"$\\{c}{{{m.group(1).strip()}}}$",
                        p,
                    )
                    p = p.replace(glyph, "")
            for mark, cmd in _ACCENT_COMB.items():
                if mark in p:
                    p = re.sub(
                        rf"({_TEX_ATOM})\s*{re.escape(mark)}",
                        lambda m, c=cmd: f"$\\{c}{{{m.group(1).strip()}}}$",
                        p,
                    )
                    p = p.replace(mark, "")
            # Wrap any leaked naked TeX macro outside `$...$`
            if "\\" in p:
                p = _NAKED_TEX_RE.sub(lambda m: f"${m.group(0)}$", p)
            out_parts.append(p)

    return "".join(out_parts)


def _reconstruct_line_math(ln: dict) -> tuple[str, int, int, bool]:
    """Reconstruct a PyMuPDF line with inline KaTeX `$...$` from font & baseline-offset spans.

    Returns (line_text, math_chars, total_chars, has_cmex).
    """
    spans = [sp for sp in ln.get("spans", []) if sp.get("text")]
    if not spans:
        return "", 0, 0, False

    # Dominant baseline & font size for this line (weighted by char length)
    sizes = [float(sp.get("size") or 10.0) for sp in spans if (sp.get("text") or "").strip()]
    base_size = max(sizes) if sizes else 10.0
    base_ys = [float((sp.get("origin") or (0, 0))[1]) for sp in spans
               if (sp.get("text") or "").strip() and float(sp.get("size") or 0) >= base_size * 0.9]
    base_y = statistics.median(base_ys) if base_ys else float((spans[0].get("origin") or (0, 0))[1])

    # Classify each span as math or prose
    flags = []
    math_chars = 0
    total_chars = 0
    has_cmex = False
    for sp in spans:
        font = sp.get("font") or ""
        txt = _fix_ligatures(sp.get("text") or "")
        st = txt.strip()
        if "CMEX" in font.upper():
            has_cmex = True
            # Map Computer Modern CMEX10 big-operator glyphs (`X`/`P` -> ∑, `Y`/`Q` -> ∏, `Z`/`R` -> ∫)
            # and strip raw CMEX underbrace glyph fragments (`|`, `{z`, `}`) so equations don't leak `$X$`
            if st in ("X", "P"):
                txt = "∑"
                st = "∑"
            elif st in ("Y", "Q"):
                txt = "∏"
                st = "∏"
            elif st in ("Z", "R"):
                txt = "∫"
                st = "∫"
            elif st in ("|", "{z", "z", "{", "}", "|{z}"):
                continue
        is_m = _span_is_math(font, txt)
        is_cmr = bool(_CMR_FONT_RE.search(font))
        sz = float(sp.get("size") or base_size)
        oy = float((sp.get("origin") or (0, base_y))[1])
        is_sub = bool(st and sz <= base_size * 0.85 and oy > base_y + 0.7)
        is_sup = bool(st and sz <= base_size * 0.85 and oy < base_y - 1.3)
        is_script = is_sub or is_sup
        if is_script and (is_m or is_cmr):
            is_m = True
        flags.append([txt, font, sz, oy, is_m, is_cmr, is_script, is_sub, is_sup])
        if st:
            total_chars += len(st)
            if is_m or is_cmr:
                math_chars += len(st)

    # Keep BibTeX alpha citation `+` superscripts (e.g. `[RWC+19]`) as plain text
    for idx in range(len(flags)):
        txt, _font, _sz, _oy, is_m, _ic, _is, _isub, isup = flags[idx]
        if isup and txt.strip() == "+":
            prev_t = flags[idx - 1][0] if idx > 0 else ""
            next_t = flags[idx + 1][0] if idx + 1 < len(flags) else ""
            if re.search(r"\[[A-Z]{2,6}$", prev_t) and re.match(r"^\d{2}[a-z]?\]", next_t):
                flags[idx][4] = False
                flags[idx][6] = False
                flags[idx][8] = False

    # Promote non-CMR scripts and short math-connector spans adjacent to math spans (up to 3 passes)
    for _pass in range(3):
        changed = False
        for idx in range(len(flags)):
            txt, _font, _sz, _oy, is_m, is_cmr, is_script, is_sub, is_sup = flags[idx]
            if is_m:
                continue
            st = txt.strip()
            if not st:
                continue
            prev_m = idx > 0 and flags[idx - 1][4]
            next_m = idx + 1 < len(flags) and flags[idx + 1][4]
            if is_script:
                prev_t = flags[idx - 1][0] if idx > 0 else ""
                # Promote script if adjacent to math OR preceded by math-like base (var/digit/paren),
                # avoiding footnote numbers after normal English words or sentence periods.
                if prev_m or next_m:
                    flags[idx][4] = True
                    changed = True
                elif is_sub and re.search(r"(?:^|[\s(\[])[A-Za-z0-9]$", prev_t):
                    flags[idx][4] = True
                    changed = True
                elif is_sup and re.search(r"(?:[)\]\d]|(?:^|[\s(\[])[A-Za-z])$", prev_t) and not re.search(r"[A-Za-z]{2,}$", prev_t):
                    flags[idx][4] = True
                    changed = True
                continue
            if prev_m or next_m:
                if is_cmr:
                    if not re.search(r"(?:[A-Za-z]{4,}\s+){2,}[A-Za-z]{4,}", st):
                        flags[idx][4] = True
                        changed = True
                elif len(st) <= 14 and not re.search(r"[A-Za-z]{3,}", st):
                    # Pure short numeric / operator / paren / single-var token touching a math span
                    if re.fullmatch(r"[\d.,;:\s()\[\]=+\-*/|<>'′~]+|[A-Za-z][\d.,;:\s()\[\]=+\-*/|<>'′~]*", st):
                        # Don't absorb lone trailing sentence punctuation at the end of a math run
                        if not (re.fullmatch(r"[.,;:]+", st) and not next_m):
                            flags[idx][4] = True
                            changed = True
        if not changed:
            break

    # Emit prose + wrapped `$...$` math runs with subscript/superscript grouping
    out: list[str] = []
    i = 0
    n = len(flags)
    while i < n:
        if not flags[i][4]:
            out.append(flags[i][0])
            i += 1
            continue
        # Gather contiguous math run (allowing single whitespace span between two math spans)
        run = []
        while i < n:
            if flags[i][4]:
                run.append(flags[i])
                i += 1
            elif not flags[i][0].strip() and i + 1 < n and flags[i + 1][4]:
                run.append(flags[i])
                i += 1
            else:
                break
        # Trim leading/trailing spaces outside the $...$ delimiters
        lead_sp = ""
        trail_sp = ""
        while run and not run[0][0].strip():
            lead_sp += run.pop(0)[0]
        while run and not run[-1][0].strip():
            trail_sp = run.pop()[0] + trail_sp
        if not run:
            out.append(lead_sp + trail_sp)
            continue

        # Build TeX expression from the run, grouping consecutive sub/super spans
        tex_parts: list[str] = []
        has_rich = False
        r_idx = 0
        while r_idx < len(run):
            txt, font, sz, oy, _im, _ic, _is, _isub, _isup = run[r_idx]
            if not txt.strip():
                tex_parts.append(" ")
                r_idx += 1
                continue
            if sz <= base_size * 0.85 and oy > base_y + 0.7:
                # Subscript group (merge adjacent subscript spans at similar lowered y)
                sub_parts = [_tex_escape_math(txt.strip(), font)]
                r_idx += 1
                while r_idx < len(run) and run[r_idx][0].strip() and run[r_idx][2] <= base_size * 0.85 and run[r_idx][3] > base_y + 0.7:
                    sub_parts.append(_tex_escape_math(run[r_idx][0].strip(), run[r_idx][1]))
                    r_idx += 1
                sub_s = _fold_math_tex("".join(sub_parts).strip())
                if sub_s:
                    tex_parts.append(f"_{{{sub_s}}}")
                    has_rich = True
                continue
            if sz <= base_size * 0.85 and oy < base_y - 1.3:
                # Superscript group (also supports nested sub-in-super like R^{d_{LLM}})
                sup_y = oy
                sup_sz = sz
                sup_parts = [_tex_escape_math(txt.strip(), font)]
                r_idx += 1
                while r_idx < len(run) and run[r_idx][0].strip() and run[r_idx][2] <= base_size * 0.85 and run[r_idx][3] < base_y - 0.5:
                    t2, f2, sz2, oy2 = run[r_idx][0].strip(), run[r_idx][1], run[r_idx][2], run[r_idx][3]
                    piece2 = _tex_escape_math(t2, f2)
                    if sz2 < sup_sz * 0.86 and oy2 > sup_y + 0.6:
                        sup_parts.append(f"_{{{piece2}}}")
                    else:
                        sup_parts.append(piece2)
                    r_idx += 1
                sup_s = _fold_math_tex("".join(sup_parts).strip())
                if sup_s:
                    tex_parts.append(f"^{{{sup_s}}}")
                    has_rich = True
                continue
            piece = _tex_escape_math(txt, font)
            if "\\" in piece or any(ch in _MATH_SYM_SET or ch in _ACCENT_CHARS or _is_unicode_math_alnum(ch) for ch in txt):
                has_rich = True
            tex_parts.append(piece)
            r_idx += 1

        tex = _fold_math_tex("".join(tex_parts))
        # Separate trailing prose punctuation (like "." or ",") outside $...$
        tail_punct = ""
        if tex and tex[-1] in ".,;:" and not tex.endswith(r"\."):
            tail_punct = tex[-1]
            tex = tex[:-1].rstrip()
        if tex and ("\\" in tex or has_rich or (len(tex) <= 3 and re.fullmatch(r"[A-Za-z]", tex))):
            # Never emit naked LaTeX outside $...$; only leave pure plain punctuation/numbers unwrapped
            if "\\" not in tex and re.fullmatch(r"[0-9.,;:()\[\]\-\s]+", tex):
                out.append(lead_sp + tex + tail_punct + trail_sp)
            else:
                out.append(f"{lead_sp}${tex}${tail_punct}{trail_sp}")
        else:
            out.append(lead_sp + tex + tail_punct + trail_sp)

    return "".join(out), math_chars, total_chars, has_cmex


def _split_long_text(t: str, size: int = 1500) -> list[str]:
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
    return out or [t]


def _normalize_para_text(raw: str) -> str:
    t = re.sub(r"[ \t]+", " ", raw).strip()
    if t.startswith("|"):
        lines = [ln.strip() for ln in t.split("\n") if ln.strip()]
        return "\n".join(lines) if all(ln.count("|") >= 2 for ln in lines) else " ".join(lines)
    return re.sub(r"\s*\n\s*", " ", t)


def _image_dims(data: bytes) -> tuple[int, int]:
    """Return (width, height) for raster bytes using Pillow if available, else (0, 0)."""
    try:
        from PIL import Image  # type: ignore
        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 0, 0


def _detect_img_ext(data: bytes, hint: str = "") -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return ".svg"
    ext = Path(urllib.parse.urlparse(hint).path).suffix.lower()
    return ext if ext in _IMG_EXT_MIME else ""


def _sanitize_svg(data: bytes) -> bytes:
    """Strip scripts and inline event handlers from SVG bytes before serving locally."""
    s = data.decode("utf-8", "replace")
    s = re.sub(r"(?is)<script\b[^>]*>.*?</script>", "", s)
    s = re.sub(r"(?is)<foreignObject\b[^>]*>.*?</foreignObject>", "", s)
    s = re.sub(r'(?i)\son[a-z]+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', "", s)
    s = re.sub(r"(?i)javascript:", "", s)
    return s.encode("utf-8")


# ---------------------------------------------------------------- HTML with figures & math


class _RichHTMLParser(HTMLParser):
    """Readable text + LaTeX math + figure/image slots from arXiv HTML or any web article."""

    SKIP = {"script", "style", "noscript", "nav", "footer", "form", "button", "iframe",
            "template", "select", "annotation", "annotation-xml", "aside"}
    BLOCK = {"p", "div", "section", "article", "tr", "br", "ul", "ol", "table", "blockquote",
             "pre", "dt", "dd", "header", "main"}
    SKIP_CLASS = frozenset((
        "ltx_bibliography", "ltx_page_footer", "ltx_page_navbar", "ltx_role_footnote",
        "ltx_authors", "ltx_dates", "package-alerts", "ltx_pagination", "ltx_toc",
        "ltx_page_header", "cookie-banner", "newsletter", "share-buttons",
    ))

    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.out: list[str] = []
        self.title = ""
        self.figures: list[dict] = []  # [{src, alt, caption}]
        self._in_title = False
        self._skip_tag: str | None = None
        self._depth = 0
        self._close: list[tuple[str, str]] = []
        self._fig_tag: str | None = None
        self._fig_depth = 0
        self._fig_imgs: list[tuple[str, str]] = []
        self._fig_cap_parts: list[str] = []
        self._cap_tag: str | None = None
        self._cap_depth = 0

    def _resolve_img(self, attrs: dict) -> tuple[str, str]:
        src = (attrs.get("src") or attrs.get("data-src") or attrs.get("data-original") or "").strip()
        if not src:
            srcset = (attrs.get("srcset") or "").strip()
            if srcset:
                src = srcset.split(",")[0].strip().split()[0]
        if not src:
            return "", ""
        if not src.startswith("data:") and self.base_url:
            src = urllib.parse.urljoin(self.base_url, src)
        alt = (attrs.get("alt") or attrs.get("title") or "").strip()
        return src, alt

    def _looks_tiny(self, attrs: dict, src: str) -> bool:
        low = src.lower()
        alt = (attrs.get("alt") or "").lower()
        cls = (attrs.get("class") or "").lower()
        if any(bad in low for bad in ("favicon", "sprite", "pixel", "tracking", "badge", "avatar", "emoji", "icon", "logo", "/static/base/")):
            return True
        if "logo" in alt or "logo" in cls or "announcement" in cls:
            return True
        for k in ("width", "height"):
            v = str(attrs.get(k) or "").strip().rstrip("px")
            if v.isdigit() and int(v) < 60:
                return True
        return False

    def handle_starttag(self, tag, attrs):
        if self._skip_tag:
            if tag == self._skip_tag:
                self._depth += 1
            return
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "base" and a.get("href"):
            self.base_url = urllib.parse.urljoin(self.base_url, a["href"].strip())
            return
        if tag == "math":
            if a.get("alttext"):
                piece = f" ${html_lib.unescape(a['alttext'])}$ "
                if self._cap_depth > 0:
                    self._fig_cap_parts.append(piece)
                else:
                    self.out.append(piece)
            self._skip_tag, self._depth = tag, 1
            return
        if tag in self.SKIP or not self.SKIP_CLASS.isdisjoint(cls.split()):
            self._skip_tag, self._depth = tag, 1
            return
        if tag == "svg":
            # Skip inline UI SVGs (arXiv diagrams are <img> or <figure><img>)
            self._skip_tag, self._depth = tag, 1
            return
        cls_tokens = cls.split()
        if self._fig_depth == 0 and "ltx_table" not in cls_tokens and (tag == "figure" or "ltx_figure" in cls_tokens):
            self._fig_tag = tag
            self._fig_depth = 1
            self._fig_imgs = []
            self._fig_cap_parts = []
            self._cap_tag = None
            self._cap_depth = 0
            return
        if self._fig_depth > 0:
            if tag == self._fig_tag:
                self._fig_depth += 1
            if self._cap_depth == 0 and (tag == "figcaption" or "ltx_caption" in cls.split()):
                self._cap_tag = tag
                self._cap_depth = 1
                return
            if self._cap_depth > 0 and tag == self._cap_tag:
                self._cap_depth += 1
            if tag == "img":
                src, alt = self._resolve_img(a)
                if src and not self._looks_tiny(a, src):
                    self._fig_imgs.append((src, alt))
                return
            return
        if tag == "img":
            src, alt = self._resolve_img(a)
            if src and not self._looks_tiny(a, src):
                idx = len(self.figures)
                self.figures.append({"src": src, "alt": alt, "caption": alt})
                self.out.append(f"\n\n[[SABHA_FIG:{idx}]]\n\n")
            return
        if tag == "title":
            self._in_title = True
        elif "ltx_title_abstract" in cls:
            self.out.append("\n\n## ")
            self._close.append((tag, "\n"))
        elif tag in ("h1", "h2", "h3", "h4"):
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if self._skip_tag:
            if tag == self._skip_tag:
                self._depth -= 1
                if self._depth == 0:
                    self._skip_tag = None
            return
        if self._fig_depth > 0:
            if self._cap_depth > 0 and tag == self._cap_tag:
                self._cap_depth -= 1
                if self._cap_depth == 0:
                    self._cap_tag = None
            if tag == self._fig_tag:
                self._fig_depth -= 1
                if self._fig_depth == 0:
                    self._fig_tag = None
                    cap = re.sub(r"\s+", " ", "".join(self._fig_cap_parts)).strip()
                    if self._fig_imgs:
                        for n, (src, alt) in enumerate(self._fig_imgs[:4]):
                            idx = len(self.figures)
                            c = cap if n == 0 else (alt or cap)
                            self.figures.append({"src": src, "alt": alt, "caption": c})
                            self.out.append(f"\n\n[[SABHA_FIG:{idx}]]\n\n")
                    elif cap:
                        self.out.append(f"\n\n{cap}\n\n")
                    self._fig_imgs = []
                    self._fig_cap_parts = []
                    self._cap_tag = None
                    self._cap_depth = 0
            return
        if tag == "title":
            self._in_title = False
        if self._close and self._close[-1][0] == tag:
            self.out.append(self._close.pop()[1])
        elif tag in ("h1", "h2", "h3", "h4", "p", "tr", "table", "section", "div", "li"):
            self.out.append("\n")

    def handle_data(self, data):
        if self._skip_tag:
            return
        if self._in_title:
            self.title += data
        elif self._cap_depth > 0:
            self._fig_cap_parts.append(data)
        elif self._fig_depth > 0:
            pass
        else:
            self.out.append(data)


def _download_html_figures(figures: list[dict], assets_dir: Path | None) -> dict[int, dict]:
    """Fetch HTML figure images concurrently and store verified ones in assets_dir."""
    if not figures or assets_dir is None:
        return {}
    assets_dir.mkdir(parents=True, exist_ok=True)
    seen_src: set[str] = set()
    jobs: list[tuple[int, dict]] = []
    for idx, f in enumerate(figures):
        src = f.get("src") or ""
        if not src or src in seen_src:
            continue
        seen_src.add(src)
        jobs.append((idx, f))
        if len(jobs) >= MAX_FIGURES:
            break

    def fetch_one(item: tuple[int, dict]) -> tuple[int, dict | None]:
        idx, f = item
        src = f["src"]
        try:
            if src.startswith("data:image/"):
                head, _, b64 = src.partition(",")
                if ";base64" not in head or not b64:
                    return idx, None
                raw = base64.b64decode(b64)
            elif re.match(r"^https?://", src, re.I):
                raw, _ctype, _ = webtools.fetch(src, timeout=18, max_bytes=8_000_000)
            else:
                return idx, None
        except Exception:
            return idx, None
        if not raw or len(raw) < 400:
            return idx, None
        ext = _detect_img_ext(raw, src)
        if not ext:
            return idx, None
        w, h = 0, 0
        if ext == ".svg":
            raw = _sanitize_svg(raw)
        else:
            w, h = _image_dims(raw)
            if w and h and (w < 85 or h < 55):
                return idx, None
        fname = f"fig_h_{idx:02d}{ext}"
        atomic_write_bytes(assets_dir / fname, raw)
        cap = (f.get("caption") or f.get("alt") or "").strip()[:500]
        return idx, {"img": fname, "caption": cap, "width": w, "height": h}

    saved: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for idx, res in pool.map(fetch_one, jobs):
            if res:
                saved[idx] = res
    return saved


def _sections_to_paras(sections: list[dict], fig_map: dict[int, dict] | None = None) -> tuple[list[dict], list[dict]]:
    """Turn [{title, text}] (with optional [[SABHA_FIG:n]] markers) into Study paras & secs."""
    fig_map = fig_map or {}
    paras: list[dict] = []
    secs: list[dict] = []
    fig_rx = re.compile(r"^\[\[SABHA_FIG:(\d+)\]\]$")
    for si, s in enumerate(sections):
        secs.append({"title": s["title"], "first": len(paras)})
        for raw in re.split(r"\n\s*\n", s["text"]):
            st = raw.strip()
            fm = fig_rx.match(st)
            if fm:
                finfo = fig_map.get(int(fm.group(1)))
                if finfo:
                    cap = finfo.get("caption") or ""
                    paras.append({
                        "sec": si, "kind": "fig",
                        "img": finfo["img"],
                        "caption": cap,
                        "width": finfo.get("width", 0),
                        "height": finfo.get("height", 0),
                        "text": cap or f"Figure ({finfo['img']})",
                    })
                continue
            t = _normalize_para_text(raw)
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
                paras[-1]["text"] += " " + t
                continue
            for piece in _split_long_text(t):
                paras.append({"sec": si, "kind": "p", "text": piece})
    paras = paras[:MAX_PARAS]
    for i, p in enumerate(paras):
        p["i"] = i
    secs = [x for x in secs if x["first"] < len(paras)]
    return paras, secs


def extract_html(html_str: str, base_url: str = "", assets_dir: Path | None = None,
                 title_hint: str = "", authors: list[str] | None = None, abstract: str = "") -> dict:
    p = _RichHTMLParser(base_url)
    try:
        p.feed(html_str)
        p.close()
    except Exception:
        pass
    title = webtools.tidy(p.title) or title_hint
    body = webtools.tidy("".join(p.out))
    fig_map = _download_html_figures(p.figures, assets_dir)
    return _finalize_from_body(body, title=title, authors=authors or [], url=base_url,
                               abstract=abstract, fig_map=fig_map)


def _finalize_from_body(body: str, *, title: str = "", authors: list[str] | None = None,
                        url: str = "", abstract: str = "", fig_map: dict[int, dict] | None = None) -> dict:
    if len(body) < 200 and not fig_map:
        raise webtools.WebError("the document text came back almost empty")
    pre, sections = webtools._split_marked(body) if "\n## " in "\n" + body else webtools._split_plain(body)
    if len(sections) < 2:
        pre, sections = "", [{"title": f"Part {i + 1}", "text": c} for i, c in enumerate(webtools._chunks(body, 9000))]
    kept = []
    for s in sections:
        if _DROP_SEC_RE.match(s["title"]):
            continue
        if s["title"].lower().strip(" .:") == "abstract":
            abstract = abstract or re.sub(r"\[\[SABHA_FIG:\d+\]\]", "", s["text"]).strip()
            continue
        if len(s["text"]) < 30 and "[[SABHA_FIG:" not in s["text"]:
            continue
        if len(s["text"]) > 14000:
            parts = webtools._chunks(s["text"], 14000)
            kept += [{"title": f"{s['title']} ({i + 1}/{len(parts)})", "text": c} for i, c in enumerate(parts)]
        else:
            kept.append(s)
    if not kept:
        raise webtools.WebError("no readable sections were found in the document")
    if not title:
        first = next((ln.strip("# ").strip() for ln in (pre or body).split("\n")
                      if ln.strip() and not ln.strip().startswith("[[SABHA_FIG:")), "")
        title = first[:160] or "Untitled document"
    if not abstract and pre:
        abstract = re.sub(r"\[\[SABHA_FIG:\d+\]\]", "", pre).strip()[-1800:]
    paras, secs = _sections_to_paras(kept, fig_map=fig_map)
    return {
        "title": title,
        "authors": list(authors or [])[:16],
        "url": url,
        "abstract": (abstract or "")[:3000],
        "sections": secs,
        "paras": paras,
    }


# ---------------------------------------------------------------- PDF layout + figure extraction


def _merge_rects(rects: list[tuple[float, float, float, float]], gap: float = 14.0) -> list[tuple[float, float, float, float]]:
    """Cluster nearby / overlapping bounding boxes (x0, y0, x1, y1) into merged figure regions."""
    if not rects:
        return []
    boxes = [list(r) for r in rects]
    changed = True
    while changed:
        changed = False
        out: list[list[float]] = []
        for b in boxes:
            merged = False
            for o in out:
                if (b[0] <= o[2] + gap and b[2] >= o[0] - gap
                        and b[1] <= o[3] + gap and b[3] >= o[1] - gap):
                    o[0] = min(o[0], b[0])
                    o[1] = min(o[1], b[1])
                    o[2] = max(o[2], b[2])
                    o[3] = max(o[3], b[3])
                    merged = True
                    changed = True
                    break
            if not merged:
                out.append(b)
        boxes = out
    return [(b[0], b[1], b[2], b[3]) for b in boxes]


def _overlap_frac(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    return inter / area_a


def _order_page_blocks(blocks: list[dict], page_w: float) -> list[dict]:
    """Column-aware reading order: top full-width -> left col -> right col -> bottom full-width."""
    if len(blocks) < 4 or page_w <= 0:
        return sorted(blocks, key=lambda b: (b["y0"], b["x0"]))
    mid = page_w * 0.5
    left = [b for b in blocks if b["x1"] <= mid + page_w * 0.045]
    right = [b for b in blocks if b["x0"] >= mid - page_w * 0.045]
    wide = [b for b in blocks if b not in left and b not in right]
    # Only treat as two-column if both sides have substantial content
    if len(left) >= 2 and len(right) >= 2:
        col_top = min(min(b["y0"] for b in left), min(b["y0"] for b in right))
        col_bot = max(max(b["y1"] for b in left), max(b["y1"] for b in right))
        top_wide = sorted([b for b in wide if b["y1"] <= col_top + 18], key=lambda b: (b["y0"], b["x0"]))
        mid_wide = [b for b in wide if b not in top_wide and b["y0"] < col_bot - 18]
        bot_wide = sorted([b for b in wide if b not in top_wide and b not in mid_wide], key=lambda b: (b["y0"], b["x0"]))
        # Put mid_wide items (e.g. full-width figure/table in middle of 2-col page) above the columns below them
        if mid_wide:
            # Sort split bands by wide divider y
            ordered = list(top_wide)
            rem_l = sorted(left, key=lambda b: b["y0"])
            rem_r = sorted(right, key=lambda b: b["y0"])
            for wblk in sorted(mid_wide, key=lambda b: b["y0"]):
                ordered.extend([b for b in rem_l if b["y1"] <= wblk["y0"] + 10])
                ordered.extend([b for b in rem_r if b["y1"] <= wblk["y0"] + 10])
                rem_l = [b for b in rem_l if b["y1"] > wblk["y0"] + 10]
                rem_r = [b for b in rem_r if b["y1"] > wblk["y0"] + 10]
                ordered.append(wblk)
            ordered.extend(rem_l)
            ordered.extend(rem_r)
            ordered.extend(bot_wide)
            return ordered
        return top_wide + sorted(left, key=lambda b: b["y0"]) + sorted(right, key=lambda b: b["y0"]) + bot_wide
    return sorted(blocks, key=lambda b: (b["y0"], b["x0"]))


def _pymupdf():
    try:
        import pymupdf as _m  # type: ignore
        return _m
    except ImportError:
        import fitz as _m  # type: ignore
        return _m


def _extract_pdf_fitz(pdf_path: Path, assets_dir: Path | None, title_hint: str = "",
                      authors_hint: list[str] | None = None, url: str = "") -> dict:
    fitz = _pymupdf()

    doc = fitz.open(str(pdf_path))
    try:
        if doc.is_encrypted:
            raise webtools.WebError("This PDF is password-protected. Unlock it first and upload again.")
        page_count = len(doc)
        if page_count == 0:
            raise webtools.WebError("This PDF has no pages.")

        meta = doc.metadata or {}
        pdf_title = (meta.get("title") or "").strip()
        if pdf_title.lower() in ("untitled", "document", "microsoft word", "powerpoint presentation") or len(pdf_title) < 4:
            pdf_title = ""
        pdf_authors = [a.strip() for a in re.split(r"[;,]|\band\b", meta.get("author") or "") if a.strip()]
        authors = list(authors_hint or pdf_authors)[:16]

        # Pass 1: collect page sizes, repeated image xrefs (logos/watermarks), font sizes, and header/footer noise
        page_sizes: list[list[float]] = []
        xref_pages: Counter[int] = Counter()
        font_sizes: list[float] = []
        edge_texts: Counter[str] = Counter()
        raw_pages: list[dict] = []

        for pno in range(page_count):
            pg = doc[pno]
            pw, ph = float(pg.rect.width), float(pg.rect.height)
            page_sizes.append([round(pw, 1), round(ph, 1)])
            seen_x = set()
            img_infos = []
            try:
                for info in pg.get_image_info(xrefs=True):
                    xr = int(info.get("xref") or 0)
                    bb = info.get("bbox")
                    if bb and len(bb) == 4:
                        img_infos.append((xr, tuple(float(v) for v in bb)))
                        if xr:
                            seen_x.add(xr)
            except Exception:
                pass
            for xr in seen_x:
                xref_pages[xr] += 1

            td = pg.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)
            tblocks: list[dict] = []
            for blk in td.get("blocks", []):
                if blk.get("type") != 0:
                    continue
                lines_txt: list[str] = []
                sizes: list[float] = []
                bold_chars = 0
                total_chars = 0
                math_chars = 0
                has_cmex = False
                for ln in blk.get("lines", []):
                    ltxt, mc, tc, cmex = _reconstruct_line_math(ln)
                    math_chars += mc
                    has_cmex = has_cmex or cmex
                    if ltxt.strip():
                        lines_txt.append(ltxt)
                    for sp in ln.get("spans", []):
                        st = _fix_ligatures(sp.get("text") or "").strip()
                        if not st:
                            continue
                        sz = float(sp.get("size") or 0)
                        if sz > 3:
                            sizes.append(sz)
                            if len(st) >= 8:
                                font_sizes.append(sz)
                        total_chars += len(st)
                        if (sp.get("flags", 0) & 16) or "bold" in (sp.get("font") or "").lower():
                            bold_chars += len(st)
                txt = _sanitize_para_math(_clean_text("\n".join(lines_txt)))
                if not txt:
                    continue
                x0, y0, x1, y1 = [float(v) for v in blk["bbox"]]
                dom_size = statistics.median(sizes) if sizes else 10.0
                is_bold = (bold_chars / max(1, total_chars)) >= 0.6
                math_ratio = math_chars / max(1, total_chars)
                tblocks.append({
                    "kind": "text", "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                    "text": txt, "size": dom_size, "bold": is_bold, "page": pno + 1,
                    "math_ratio": math_ratio, "has_cmex": has_cmex, "n_lines": len(lines_txt),
                })
                if page_count >= 3 and len(txt) < 110 and (y1 < ph * 0.095 or y0 > ph * 0.905):
                    norm_edge = re.sub(r"\d+", "#", txt.lower()).strip()
                    edge_texts[norm_edge] += 1
            raw_pages.append({"pno": pno, "pw": pw, "ph": ph, "tblocks": tblocks, "imgs": img_infos})

        body_size = statistics.median(font_sizes) if font_sizes else 10.0
        noise_edges = {k for k, cnt in edge_texts.items() if cnt >= max(3, int(page_count * 0.35))}
        repeated_xrefs = {xr for xr, cnt in xref_pages.items() if cnt >= 3 and page_count >= 4}

        # Pass 2: extract figures + crisp display equations (kind='eq')
        if assets_dir is not None:
            assets_dir.mkdir(parents=True, exist_ok=True)
        fig_count = 0
        eq_count = 0
        all_items: list[dict] = []  # unified stream of text + fig + eq items across pages

        for rp in raw_pages:
            pno, pw, ph = rp["pno"], rp["pw"], rp["ph"]
            pg = doc[pno]
            # Filter header/footer noise & bare page numbers
            tblocks = []
            for b in rp["tblocks"]:
                txt = b["text"]
                if re.fullmatch(r"\d{1,4}", txt) and (b["y1"] < ph * 0.10 or b["y0"] > ph * 0.89):
                    continue
                if page_count >= 3 and len(txt) < 110 and (b["y1"] < ph * 0.095 or b["y0"] > ph * 0.905):
                    if re.sub(r"\d+", "#", txt.lower()).strip() in noise_edges:
                        continue
                tblocks.append(b)

            # Collect graphic candidates on this page (raster + vector clusters)
            fig_items: list[dict] = []
            covered_boxes: list[tuple[float, float, float, float]] = []
            if assets_dir is not None and fig_count < MAX_FIGURES:
                raster_boxes: list[tuple[float, float, float, float]] = []
                for xr, bb in rp["imgs"]:
                    if xr in repeated_xrefs:
                        continue
                    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
                    if bw >= 35 and bh >= 30 and not (bw > pw * 0.96 and bh > ph * 0.94):
                        raster_boxes.append(bb)

                draw_boxes: list[tuple[float, float, float, float]] = []
                try:
                    for d in pg.get_drawings():
                        r = d.get("rect")
                        if not r:
                            continue
                        x0, y0, x1, y1 = float(r.x0), float(r.y0), float(r.x1), float(r.y1)
                        bw, bh = x1 - x0, y1 - y0
                        # Skip full-page background boxes and hairline page margins
                        if bw > pw * 0.95 and bh > ph * 0.90:
                            continue
                        if bw < 2 and bh < 2:
                            continue
                        if y1 < ph * 0.05 or y0 > ph * 0.95:
                            continue
                        draw_boxes.append((x0, y0, x1, y1))
                except Exception:
                    pass

                # Limit drawing rects before clustering on ultra-dense vector CAD/maps
                if len(draw_boxes) > 600:
                    # Group into coarse 16pt grid buckets first
                    grid: dict[tuple[int, int], list[float]] = {}
                    for x0, y0, x1, y1 in draw_boxes:
                        k = (int(x0 // 32), int(y0 // 32))
                        if k not in grid:
                            grid[k] = [x0, y0, x1, y1]
                        else:
                            g = grid[k]
                            g[0], g[1] = min(g[0], x0), min(g[1], y0)
                            g[2], g[3] = max(g[2], x1), max(g[3], y1)
                    draw_boxes = [(g[0], g[1], g[2], g[3]) for g in grid.values()]

                graphic_clusters = _merge_rects(raster_boxes + draw_boxes, gap=16.0)
                graphic_clusters = [
                    r for r in graphic_clusters
                    if (r[2] - r[0]) >= 75 and (r[3] - r[1]) >= 48
                    and not ((r[2] - r[0]) / max(1.0, r[3] - r[1]) > 10.0)
                ]

                def save_crop(rect: tuple[float, float, float, float], caption: str, idx_on_page: int) -> dict | None:
                    nonlocal fig_count
                    if fig_count >= MAX_FIGURES:
                        return None
                    pad = 6.0
                    clip = fitz.Rect(
                        max(0.0, rect[0] - pad), max(0.0, rect[1] - pad),
                        min(pw, rect[2] + pad), min(ph, rect[3] + pad),
                    )
                    if clip.width < 70 or clip.height < 48:
                        return None
                    scale = min(2.2, 1800.0 / max(clip.width, clip.height, 1.0))
                    scale = max(scale, 1.35)
                    pix = pg.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), alpha=False)
                    if pix.width < 90 or pix.height < 60:
                        return None
                    fname = f"fig_p{pno + 1}_{idx_on_page}.png"
                    atomic_write_bytes(assets_dir / fname, pix.tobytes("png"))
                    fig_count += 1
                    covered_boxes.append(rect)
                    return {
                        "kind": "fig", "img": fname, "caption": caption[:500],
                        "width": pix.width, "height": pix.height,
                        "page": pno + 1,
                        "x0": rect[0], "y0": rect[1], "x1": rect[2], "y1": rect[3],
                        "bbox": [round(rect[0] / pw, 4), round(rect[1] / ph, 4),
                                 round(rect[2] / pw, 4), round(rect[3] / ph, 4)],
                        "text": caption or f"Figure on page {pno + 1}",
                    }

                # Pass A: Caption-anchored figures (captures vector TikZ/matplotlib + multi-panel figures)
                page_fig_idx = 0
                caption_blocks = [b for b in tblocks if _CAPTION_RE.match(b["text"]) and len(b["text"]) < 900]
                for cb in caption_blocks:
                    if fig_count >= MAX_FIGURES:
                        break
                    cx0, cy0, cx1, cy1 = cb["x0"], cb["y0"], cb["x1"], cb["y1"]
                    # Check graphic clusters above caption (standard for figures)
                    above = [
                        r for r in graphic_clusters
                        if r[3] <= cy0 + 22 and r[1] >= max(0.0, cy0 - ph * 0.62)
                        and (r[2] >= cx0 - 40 and r[0] <= cx1 + 40)
                        and not any(_overlap_frac(r, c) > 0.65 for c in covered_boxes)
                    ]
                    if not above:
                        # Fallback: graphic cluster immediately below caption
                        above = [
                            r for r in graphic_clusters
                            if r[1] >= cy1 - 14 and r[3] <= min(ph, cy1 + ph * 0.55)
                            and (r[2] >= cx0 - 40 and r[0] <= cx1 + 40)
                            and not any(_overlap_frac(r, c) > 0.65 for c in covered_boxes)
                        ]
                    if not above:
                        continue
                    # Merge clusters belonging to this figure (closest vertical band)
                    above.sort(key=lambda r: abs(cy0 - r[3]))
                    union = list(above[0])
                    for r in above[1:]:
                        # Include side-by-side panels (a), (b) or stacked sub-charts within 40pt
                        if (r[1] <= union[3] + 45 and r[3] >= union[1] - 45):
                            union[0] = min(union[0], r[0])
                            union[1] = min(union[1], r[1])
                            union[2] = max(union[2], r[2])
                            union[3] = max(union[3], r[3])
                    page_fig_idx += 1
                    item = save_crop((union[0], union[1], union[2], union[3]), cb["text"].replace("\n", " "), page_fig_idx)
                    if item:
                        fig_items.append(item)

                # Pass B: Standalone large raster images not already covered by a captioned figure
                for bb in _merge_rects(raster_boxes, gap=10.0):
                    if fig_count >= MAX_FIGURES:
                        break
                    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
                    if bw < 110 or bh < 75:
                        continue
                    if (bw / max(1.0, bh)) > 7.5 or (bh / max(1.0, bw)) > 7.5:
                        continue
                    if any(_overlap_frac(bb, c) > 0.45 for c in covered_boxes):
                        continue
                    # Look for a nearby caption within 45pt below or above
                    near_cap = ""
                    for b in tblocks:
                        if (abs(b["y0"] - bb[3]) < 45 or abs(bb[1] - b["y1"]) < 35) and b["x1"] >= bb[0] - 20 and b["x0"] <= bb[2] + 20:
                            if _CAPTION_RE.match(b["text"]) or _TABLE_CAP_RE.match(b["text"]):
                                near_cap = b["text"].replace("\n", " ")
                                break
                    page_fig_idx += 1
                    item = save_crop(bb, near_cap, page_fig_idx)
                    if item:
                        fig_items.append(item)

            # Drop text blocks that lie strictly inside a cropped figure (axis labels / diagram labels!)
            kept_tblocks = []
            for b in tblocks:
                bb = (b["x0"], b["y0"], b["x1"], b["y1"])
                if not _CAPTION_RE.match(b["text"]) and any(_overlap_frac(bb, c) > 0.72 for c in covered_boxes):
                    continue
                b["bbox"] = [round(b["x0"] / pw, 4), round(b["y0"] / ph, 4),
                             round(b["x1"] / pw, 4), round(b["y1"] / ph, 4)]
                kept_tblocks.append(b)

            # Pass 2b: Detect & crop crisp display equations (`kind: "eq"`) so multi-line LaTeX
            # equations (fractions, big brackets, integrals, expectations) render losslessly!
            eq_items: list[dict] = []
            consumed_eq_ids: set[int] = set()
            if assets_dir is not None and eq_count < MAX_EQUATIONS:
                def _is_eq_tag(b: dict) -> str:
                    s = re.sub(r"\s+", " ", b["text"]).strip()
                    m = re.search(r"(\(\d{1,3}(?:\.\d{1,2})?[a-z]?\))$", s)
                    if m and len(s) <= 14 and b["x0"] > pw * 0.36:
                        return m.group(1)
                    return ""

                def _is_math_block(b: dict) -> bool:
                    s = b["text"]
                    if len(s) > 420 or _CAPTION_RE.match(s) or _TABLE_CAP_RE.match(s):
                        return False
                    # Count normal multi-letter English prose words (outside LaTeX commands)
                    plain = re.sub(r"\\[a-zA-Z]+", " ", s)
                    eng_words = re.findall(r"\b[a-z]{4,}\b", plain)
                    if len(eng_words) >= 8 and b.get("math_ratio", 0.0) < 0.55:
                        return False
                    return bool(
                        b.get("has_cmex")
                        or b.get("math_ratio", 0.0) >= 0.48
                        or (b.get("math_ratio", 0.0) >= 0.30 and any(op in s for op in ("=", "\\le", "\\ge", "\\approx", "\\sum", "\\int", "\\mathbb", "\\mathcal")))
                    )

                def _same_col(a: dict, b: dict) -> bool:
                    # For left-column tags (x0 < 0.54*pw), don't pull right-column blocks across the gutter
                    if a["x0"] < pw * 0.54:
                        return b["x0"] < pw * 0.52
                    return True

                # Anchor 1: Right-aligned numbered equation tags `(1)`, `(8)`, etc. (works in 1-col & 2-col!)
                page_eq_idx = 0
                for idx_b, b in enumerate(kept_tblocks):
                    if idx_b in consumed_eq_ids or eq_count >= MAX_EQUATIONS:
                        continue
                    tag = _is_eq_tag(b)
                    single_blk_eq = False
                    if not tag:
                        s_flat = re.sub(r"\s+", " ", b["text"]).strip()
                        m_inline_tag = re.search(r"\s+(\(\d{1,3}(?:\.\d{1,2})?[a-z]?\))$", s_flat)
                        if m_inline_tag and len(s_flat) >= 16 and b.get("n_lines", 1) <= 6 and _is_math_block(b):
                            tag = m_inline_tag.group(1)
                            single_blk_eq = True
                        else:
                            continue
                    # Gather all math blocks vertically overlapping or closely bracketing this equation tag
                    band_y0, band_y1 = b["y0"] - 18.0, b["y1"] + 16.0
                    members = [idx_b]
                    changed = True
                    while changed:
                        changed = False
                        for j, ob in enumerate(kept_tblocks):
                            if j in members or j in consumed_eq_ids:
                                continue
                            if not _is_math_block(ob) or not _same_col(b, ob):
                                continue
                            # Same vertical band (allow multi-line aligned equations up to 16pt gap)
                            if ob["y1"] >= band_y0 - 14.0 and ob["y0"] <= band_y1 + 14.0:
                                members.append(j)
                                band_y0 = min(band_y0, ob["y0"])
                                band_y1 = max(band_y1, ob["y1"])
                                changed = True
                    if len(members) < 2 and not single_blk_eq:
                        continue
                    xs0 = [kept_tblocks[j]["x0"] for j in members]
                    ys0 = [kept_tblocks[j]["y0"] for j in members]
                    xs1 = [kept_tblocks[j]["x1"] for j in members]
                    ys1 = [kept_tblocks[j]["y1"] for j in members]
                    rect = (min(xs0), min(ys0), max(xs1), max(ys1))
                    if (rect[2] - rect[0]) < 80 or (rect[3] - rect[1]) < 10 or (rect[3] - rect[1]) > ph * 0.38:
                        continue
                    pad_x, pad_y = 10.0, 6.0
                    clip = fitz.Rect(max(0.0, rect[0] - pad_x), max(0.0, rect[1] - pad_y),
                                     min(pw, rect[2] + pad_x), min(ph, rect[3] + pad_y))
                    scale = min(2.6, 1800.0 / max(clip.width, clip.height, 1.0))
                    pix = pg.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), alpha=False)
                    page_eq_idx += 1
                    fname = f"eq_p{pno + 1}_{page_eq_idx}.png"
                    atomic_write_bytes(assets_dir / fname, pix.tobytes("png"))
                    eq_count += 1
                    consumed_eq_ids.update(members)
                    eq_text = " ".join(kept_tblocks[j]["text"] for j in sorted(members, key=lambda k: (kept_tblocks[k]["y0"], kept_tblocks[k]["x0"])))
                    eq_items.append({
                        "kind": "eq", "img": fname, "eq_num": tag,
                        "width": pix.width, "height": pix.height,
                        "page": pno + 1,
                        "x0": rect[0], "y0": rect[1], "x1": rect[2], "y1": rect[3],
                        "bbox": [round(rect[0] / pw, 4), round(rect[1] / ph, 4),
                                 round(rect[2] / pw, 4), round(rect[3] / ph, 4)],
                        "text": f"Equation {tag}: {eq_text}"[:700],
                    })

                # Anchor 2: Unnumbered display equation blocks containing CMEX big brackets/integrals
                for idx_b, b in enumerate(kept_tblocks):
                    if idx_b in consumed_eq_ids or eq_count >= MAX_EQUATIONS:
                        continue
                    if not (b.get("has_cmex") and _is_math_block(b)):
                        continue
                    band_y0, band_y1 = b["y0"] - 8.0, b["y1"] + 8.0
                    members = [idx_b]
                    for j, ob in enumerate(kept_tblocks):
                        if j in members or j in consumed_eq_ids or not _is_math_block(ob):
                            continue
                        if ob["y1"] >= band_y0 - 10.0 and ob["y0"] <= band_y1 + 10.0:
                            members.append(j)
                            band_y0 = min(band_y0, ob["y0"])
                            band_y1 = max(band_y1, ob["y1"])
                    rect = (
                        min(kept_tblocks[j]["x0"] for j in members),
                        min(kept_tblocks[j]["y0"] for j in members),
                        max(kept_tblocks[j]["x1"] for j in members),
                        max(kept_tblocks[j]["y1"] for j in members),
                    )
                    if (rect[2] - rect[0]) < 80 or (rect[3] - rect[1]) > ph * 0.34:
                        continue
                    clip = fitz.Rect(max(0.0, rect[0] - 10.0), max(0.0, rect[1] - 6.0),
                                     min(pw, rect[2] + 10.0), min(ph, rect[3] + 6.0))
                    scale = min(2.6, 1800.0 / max(clip.width, clip.height, 1.0))
                    pix = pg.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), alpha=False)
                    page_eq_idx += 1
                    fname = f"eq_p{pno + 1}_{page_eq_idx}.png"
                    atomic_write_bytes(assets_dir / fname, pix.tobytes("png"))
                    eq_count += 1
                    consumed_eq_ids.update(members)
                    eq_text = " ".join(kept_tblocks[j]["text"] for j in sorted(members, key=lambda k: (kept_tblocks[k]["y0"], kept_tblocks[k]["x0"])))
                    eq_items.append({
                        "kind": "eq", "img": fname, "eq_num": "",
                        "width": pix.width, "height": pix.height,
                        "page": pno + 1,
                        "x0": rect[0], "y0": rect[1], "x1": rect[2], "y1": rect[3],
                        "bbox": [round(rect[0] / pw, 4), round(rect[1] / ph, 4),
                                 round(rect[2] / pw, 4), round(rect[3] / ph, 4)],
                        "text": f"Equation: {eq_text}"[:700],
                    })

                if consumed_eq_ids:
                    kept_tblocks = [b for idx_b, b in enumerate(kept_tblocks) if idx_b not in consumed_eq_ids]

            ordered = _order_page_blocks(kept_tblocks + fig_items + eq_items, pw)
            all_items.extend(ordered)

        # Pass 3: detect title, abstract, sections & paragraphs while preserving page + bbox + figures
        inferred_title = pdf_title
        if inferred_title and re.match(r"^arXiv:\s*\d{4}\.\d+", inferred_title, re.I):
            inferred_title = ""
        if not inferred_title:
            # Largest-font horizontal text block on page 1 in top 45% (skip vertical arXiv margin stamps)
            p1_texts = [
                x for x in all_items
                if x["kind"] == "text" and x["page"] == 1 and x["bbox"][1] < 0.45
                and not re.match(r"^arXiv:\s*\d{4}\.\d+", x["text"].strip(), re.I)
                and not ((x["bbox"][2] - x["bbox"][0]) < 0.08 and (x["bbox"][3] - x["bbox"][1]) > 0.18)
            ]
            if p1_texts:
                top_blk = max(p1_texts, key=lambda b: (b["size"], -b["y0"]))
                if top_blk["size"] >= body_size * 1.15 and len(top_blk["text"]) <= 220:
                    inferred_title = top_blk["text"].replace("\n", " ").strip()
        title = inferred_title or title_hint or pdf_path.stem

        # Check for scanned/image-only PDF (very little extracted text)
        total_text_chars = sum(len(x["text"]) for x in all_items if x["kind"] == "text")
        if total_text_chars < 150 and assets_dir is not None:
            # Render first up to 16 pages as visual figure cards so user can still read & inspect!
            paras, secs = [], [{"title": "Document Pages", "first": 0}]
            for pno in range(min(page_count, 16)):
                pg = doc[pno]
                pix = pg.get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False)
                fname = f"fig_page_{pno + 1}.png"
                atomic_write_bytes(assets_dir / fname, pix.tobytes("png"))
                paras.append({
                    "i": len(paras), "sec": 0, "kind": "fig", "img": fname,
                    "caption": f"Page {pno + 1} of {page_count} (scanned PDF — view Original for full zoom)",
                    "page": pno + 1, "bbox": [0.0, 0.0, 1.0, 1.0],
                    "width": pix.width, "height": pix.height,
                    "text": f"Page {pno + 1} of {page_count}",
                })
            return {
                "title": title, "authors": authors, "url": url,
                "abstract": "Scanned or image-based PDF. Original pages are shown below and in Original view.",
                "sections": secs, "paras": paras,
                "has_pdf": True, "page_count": page_count, "page_sizes": page_sizes,
            }

        # Segment into sections & paragraphs
        paras: list[dict] = []
        secs: list[dict] = []
        abstract = ""
        in_abstract = False
        dropped_tail = False
        cur_sec = -1

        def ensure_sec(sec_title: str) -> int:
            nonlocal cur_sec
            cur_sec = len(secs)
            secs.append({"title": sec_title[:100], "first": len(paras)})
            return cur_sec

        for item in all_items:
            if dropped_tail:
                break
            if item["kind"] == "fig":
                if cur_sec < 0:
                    ensure_sec("Document")
                paras.append({
                    "sec": cur_sec, "kind": "fig", "img": item["img"],
                    "caption": item.get("caption", ""), "width": item.get("width", 0),
                    "height": item.get("height", 0), "page": item["page"],
                    "bbox": item["bbox"], "text": item.get("caption") or f"Figure (p. {item['page']})",
                })
                continue
            if item["kind"] == "eq":
                if cur_sec < 0:
                    ensure_sec("Document")
                paras.append({
                    "sec": cur_sec, "kind": "eq", "img": item["img"],
                    "eq_num": item.get("eq_num", ""), "width": item.get("width", 0),
                    "height": item.get("height", 0), "page": item["page"],
                    "bbox": item["bbox"], "text": item.get("text") or f"Equation (p. {item['page']})",
                })
                continue

            txt = item["text"]
            flat = re.sub(r"\s+", " ", txt).strip()
            if not flat:
                continue
            # Skip title echo and vertical arXiv margin watermarks on page 1
            if item["page"] == 1 and (
                (item["bbox"][1] < 0.35 and flat.lower() == title.lower())
                or re.match(r"^arXiv:\s*\d{4}\.\d+", flat, re.I)
            ):
                continue

            # Detect abstract heading or inline "Abstract—..." / "Abstract. ..."
            m_abs = re.match(r"^abstract\s*[:.\-–—]\s*(.+)$", flat, re.I)
            if m_abs and not abstract and item["page"] <= 2:
                abstract = m_abs.group(1).strip()
                in_abstract = True
                continue
            if flat.lower().strip(" .:") == "abstract" and not abstract and item["page"] <= 2:
                in_abstract = True
                continue

            # Heading heuristics
            is_short = len(flat) < 105 and "\n" not in txt
            is_big = item["size"] >= body_size * 1.14
            m_num = _NUM_HEAD_RE.match(flat) if is_short else None
            m_named = _NAMED_HEAD_RE.match(flat) if is_short else None
            is_heading = bool(
                (m_named and (is_big or item["bold"] or len(flat) < 40))
                or (m_num and (is_big or item["bold"]))
                or (is_short and is_big and not re.search(r"[.!?]$", flat) and len(flat) >= 3)
            )
            # Never treat a figure/table caption as a section heading
            if _CAPTION_RE.match(flat) or _TABLE_CAP_RE.match(flat):
                is_heading = False

            if is_heading:
                if _DROP_SEC_RE.match(flat):
                    dropped_tail = True
                    break
                in_abstract = False
                is_sub = bool(m_num and "." in m_num.group(1)) or (item["size"] < body_size * 1.22 and cur_sec >= 0 and not m_named and not (m_num and "." not in m_num.group(1)))
                if is_sub and cur_sec >= 0:
                    paras.append({"sec": cur_sec, "kind": "h", "text": flat, "page": item["page"], "bbox": item["bbox"]})
                else:
                    ensure_sec(flat)
                continue

            if in_abstract and len(abstract) < 2200 and item["page"] <= 2:
                abstract = (abstract + " " + flat).strip()
                if len(abstract) > 250:
                    in_abstract = False
                continue

            if cur_sec < 0:
                # Skip author/affiliation line before first section if very short & page 1 top
                if item["page"] == 1 and item["bbox"][1] < 0.35 and len(flat) < 180 and ("@" in flat or "university" in flat.lower() or "institute" in flat.lower() or "google" in flat.lower() or "meta" in flat.lower()):
                    if not authors:
                        authors = [a.strip() for a in re.split(r"[,;•*†‡]+", flat.split("@")[0]) if 2 < len(a.strip()) < 45][:12]
                    continue
                ensure_sec("Introduction" if secs == [] else "Document")

            # Merge tiny orphan fragment into previous paragraph on same page & section
            if (len(flat) < 55 and paras and paras[-1]["kind"] == "p" and paras[-1]["sec"] == cur_sec
                    and paras[-1].get("page") == item["page"] and not _CAPTION_RE.match(flat)):
                paras[-1]["text"] += " " + flat
                pb = paras[-1].get("bbox")
                if pb:
                    paras[-1]["bbox"] = [min(pb[0], item["bbox"][0]), min(pb[1], item["bbox"][1]),
                                         max(pb[2], item["bbox"][2]), max(pb[3], item["bbox"][3])]
                continue

            for piece in _split_long_text(flat):
                paras.append({
                    "sec": cur_sec, "kind": "p", "text": piece,
                    "page": item["page"], "bbox": item["bbox"],
                })

        paras = paras[:MAX_PARAS]
        for i, p in enumerate(paras):
            p["i"] = i
            if p.get("kind") in ("p", "h", "eq") and p.get("text"):
                p["text"] = _sanitize_para_math(p["text"])
        abstract = _sanitize_para_math(abstract) if abstract else abstract
        secs = [s for s in secs if s["first"] < len(paras)]
        # Deduplicate empty sections that point to the exact same paragraph index
        dedup_secs = []
        for s in secs:
            if dedup_secs and dedup_secs[-1]["first"] == s["first"]:
                dedup_secs[-1] = s
            else:
                dedup_secs.append(s)
        secs = dedup_secs or [{"title": "Document", "first": 0}]
        # Re-index sec pointers cleanly
        for idx_s, s in enumerate(secs):
            nxt = secs[idx_s + 1]["first"] if idx_s + 1 < len(secs) else len(paras)
            for p in paras[s["first"]:nxt]:
                p["sec"] = idx_s

        if not any(p["kind"] in ("p", "fig") for p in paras):
            raise webtools.WebError("no readable paragraphs or figures were found in this PDF")

        return {
            "title": title[:200],
            "authors": authors[:16],
            "url": url,
            "abstract": abstract[:3000],
            "sections": secs,
            "paras": paras,
            "has_pdf": True,
            "page_count": page_count,
            "page_sizes": page_sizes,
        }
    finally:
        doc.close()


def _extract_pdf_pypdf(pdf_path: Path, assets_dir: Path | None, title_hint: str = "",
                       authors_hint: list[str] | None = None, url: str = "") -> dict:
    """Graceful fallback when PyMuPDF is not installed: pypdf text + embedded XObject images."""
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        raise webtools.WebError("This PDF is password-protected. Unlock it first and upload again.")
    page_count = len(reader.pages)
    if page_count == 0:
        raise webtools.WebError("This PDF has no pages.")

    meta = reader.metadata or {}
    title = str(meta.get("/Title") or "").strip() or title_hint or pdf_path.stem
    raw_author = str(meta.get("/Author") or "").strip()
    authors = list(authors_hint or ([a.strip() for a in re.split(r"[;,]|\band\b", raw_author) if a.strip()]))[:16]

    if assets_dir is not None:
        assets_dir.mkdir(parents=True, exist_ok=True)
    fig_map: dict[int, dict] = {}
    fig_idx = 0
    page_texts: list[str] = []
    page_sizes: list[list[float]] = []

    for pno, pg in enumerate(reader.pages):
        box = pg.mediabox
        page_sizes.append([round(float(box.width), 1), round(float(box.height), 1)])
        txt = _clean_text(pg.extract_text() or "")
        markers: list[str] = []
        if assets_dir is not None and fig_idx < MAX_FIGURES:
            try:
                for img in getattr(pg, "images", []):
                    if fig_idx >= MAX_FIGURES:
                        break
                    data = img.data
                    if not data or len(data) < 2500:
                        continue
                    ext = _detect_img_ext(data, getattr(img, "name", ""))
                    if not ext:
                        continue
                    w, h = _image_dims(data)
                    if w and h and (w < 110 or h < 75):
                        continue
                    fname = f"fig_p{pno + 1}_{fig_idx}.png" if ext == ".png" else f"fig_p{pno + 1}_{fig_idx}{ext}"
                    atomic_write_bytes(assets_dir / fname, data)
                    fig_map[fig_idx] = {"img": fname, "caption": f"Figure from page {pno + 1}", "width": w, "height": h}
                    markers.append(f"[[SABHA_FIG:{fig_idx}]]")
                    fig_idx += 1
            except Exception:
                pass
        if markers:
            txt = (txt + "\n\n" + "\n\n".join(markers)).strip()
        if txt:
            page_texts.append(txt)

    body = "\n\n".join(page_texts)
    out = _finalize_from_body(body, title=title, authors=authors, url=url, fig_map=fig_map)
    out.update(has_pdf=True, page_count=page_count, page_sizes=page_sizes)
    return out


def extract_pdf(pdf_path: Path, assets_dir: Path | None = None, *, title_hint: str = "",
                authors_hint: list[str] | None = None, url: str = "") -> dict:
    """Extract layout-aware text, figures, page numbers & bboxes from any PDF."""
    try:
        _pymupdf()
        return _extract_pdf_fitz(pdf_path, assets_dir, title_hint=title_hint, authors_hint=authors_hint, url=url)
    except ImportError:
        pass
    try:
        import pypdf  # noqa: F401
        return _extract_pdf_pypdf(pdf_path, assets_dir, title_hint=title_hint, authors_hint=authors_hint, url=url)
    except ImportError:
        pass
    # Last resort: pdftotext CLI
    text = webtools.tidy(webtools.pdf_to_text(pdf_path.read_bytes()))
    out = _finalize_from_body(text, title=title_hint or pdf_path.stem, authors=authors_hint or [], url=url)
    out.update(has_pdf=True, page_count=0, page_sizes=[])
    return out


def render_pdf_page(pdf_path: Path, page_num: int, out_path: Path, scale: float = 1.75) -> Path:
    """Render 1-indexed PDF page to PNG/JPEG (cached at out_path). Raises WebError if unavailable."""
    if out_path.is_file() and out_path.stat().st_size > 100:
        return out_path
    try:
        fitz = _pymupdf()
    except ImportError:
        raise webtools.WebError("PyMuPDF is not installed on this box for page rendering") from None
    doc = fitz.open(str(pdf_path))
    try:
        if page_num < 1 or page_num > len(doc):
            raise webtools.WebError(f"page {page_num} out of range (1..{len(doc)})")
        pg = doc[page_num - 1]
        # Keep max dimension <= 1900px so pages stay crisp yet fast over tunnels
        max_dim = max(float(pg.rect.width), float(pg.rect.height), 1.0)
        eff = min(scale, 1900.0 / max_dim)
        pix = pg.get_pixmap(matrix=fitz.Matrix(eff, eff), alpha=False)
        if out_path.suffix.lower() in (".jpg", ".jpeg"):
            atomic_write_bytes(out_path, pix.tobytes("jpeg", jpg_quality=84))
        else:
            atomic_write_bytes(out_path, pix.tobytes("png"))
        return out_path
    finally:
        doc.close()


_CAP_RE = re.compile(r"\b(?:Figure|Fig\.?|Table|Algorithm|Listing|Equation|Eq\.?)\s*[\dA-Z]+(?:[.\-–][\dA-Za-z]+)*[^\n]{0,220}", re.I)


def _looks_noisy_ocr(text: str) -> bool:
    """Heuristic: detect garbled embedded OCR layers in old scanned PDFs so high-DPI Tesseract runs on the crop."""
    t = (text or "").strip()
    if len(t) < 35:
        return True
    words = t.split()
    if not words:
        return True
    weird = sum(1 for w in words if re.search(r"[^A-Za-z0-9.,;:!?()\[\]{}\-+=/\\'\"%$]", w) or (len(w) >= 5 and sum(c.isupper() for c in w) >= 3 and any(c.islower() for c in w)))
    return (weird / len(words)) > 0.22


def _ocr_image_bytes(png_path: Path) -> str:
    """Run local Tesseract OCR on a cropped PNG if tesseract is installed on the box."""
    import shutil
    import subprocess
    exe = shutil.which("tesseract")
    if not exe:
        return ""
    for psm in ("6", "11"):
        try:
            r = subprocess.run(
                [exe, str(png_path), "stdout", "--psm", psm, "-l", "eng"],
                capture_output=True, text=True, timeout=14,
            )
            txt = (r.stdout or "").strip()
            if txt and len(txt) >= 8:
                return re.sub(r"\n{3,}", "\n\n", txt)[:3500]
        except Exception:
            continue
    return ""


def extract_pdf_region(pdf_path: Path, page_num: int, bbox: list[float], assets_dir: Path) -> dict:
    """Crop an exact normalized [x0, y0, x1, y1] region from page_num, extract embedded text + OCR + nearby caption."""
    try:
        fitz = _pymupdf()
    except ImportError:
        raise webtools.WebError("PyMuPDF is not installed on this box for region cropping") from None
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise webtools.WebError("bbox must be [x0, y0, x1, y1]")
    x0, y0, x1, y1 = [max(0.0, min(1.0, float(v))) for v in bbox]
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    if (x1 - x0) < 0.015:
        cx = (x0 + x1) * 0.5
        x0, x1 = max(0.0, cx - 0.04), min(1.0, cx + 0.04)
    if (y1 - y0) < 0.012:
        cy = (y0 + y1) * 0.5
        y0, y1 = max(0.0, cy - 0.03), min(1.0, cy + 0.03)

    doc = fitz.open(str(pdf_path))
    try:
        if page_num < 1 or page_num > len(doc):
            raise webtools.WebError(f"page {page_num} out of range (1..{len(doc)})")
        pg = doc[page_num - 1]
        pw, ph = float(pg.rect.width), float(pg.rect.height)
        rect = fitz.Rect(x0 * pw, y0 * ph, x1 * pw, y1 * ph)

        # Render crisp high-DPI crop PNG
        import hashlib
        assets_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(f"{page_num}:{x0:.4f},{y0:.4f},{x1:.4f},{y1:.4f}".encode()).hexdigest()[:10]
        img_name = f"reg_p{page_num}_{key}.png"
        out_path = assets_dir / img_name
        if not (out_path.is_file() and out_path.stat().st_size > 100):
            rdim = max(rect.width, rect.height, 1.0)
            eff = min(2.8, 1600.0 / rdim)
            eff = max(eff, 1.5)
            pix = pg.get_pixmap(matrix=fitz.Matrix(eff, eff), clip=rect, alpha=False)
            atomic_write_bytes(out_path, pix.tobytes("png"))

        pdf_text = re.sub(r"\s+\n", "\n", (pg.get_text("text", clip=rect) or "").strip())
        # Look for nearby Figure / Table / Equation captions right below or above the selected box
        below = fitz.Rect(max(0.0, (x0 - 0.08) * pw), min(ph, y1 * ph), min(pw, (x1 + 0.08) * pw), min(ph, (y1 + 0.09) * ph))
        above = fitz.Rect(max(0.0, (x0 - 0.08) * pw), max(0.0, (y0 - 0.07) * ph), min(pw, (x1 + 0.08) * pw), max(0.0, y0 * ph))
        near_txt = (pg.get_text("text", clip=below) or "") + "\n" + (pg.get_text("text", clip=above) or "")
        m_cap = _CAP_RE.search(pdf_text) or _CAP_RE.search(near_txt)
        caption = re.sub(r"\s+", " ", m_cap.group(0)).strip() if m_cap else ""

        # Check if region contains diagrams/vector drawings or raster image scans
        has_img = False
        try:
            for info in pg.get_image_info(xrefs=False):
                ib = info.get("bbox")
                if ib and fitz.Rect(ib).intersects(rect):
                    has_img = True
                    break
        except Exception:
            pass
        n_drawings = 0
        try:
            for d in pg.get_drawings():
                dr = d.get("rect")
                if dr and fitz.Rect(dr).intersects(rect):
                    n_drawings += 1
                    if n_drawings >= 8:
                        break
        except Exception:
            pass

        # Run crisp Tesseract OCR when embedded text is sparse, noisy/garbled (old scanned PDFs), or visual diagram
        ocr_text = ""
        if len(pdf_text) < 320 or _looks_noisy_ocr(pdf_text) or has_img or n_drawings >= 6:
            ocr_text = _ocr_image_bytes(out_path)

        # Classify region kind cleanly
        area = (x1 - x0) * (y1 - y0)
        if caption and re.match(r"^(?:Figure|Fig\.?|Table|Algorithm)", caption, re.I):
            kind = "figure"
        elif (has_img or n_drawings >= 8) and area >= 0.045 and len(pdf_text) < 350:
            kind = "figure"
        elif area < 0.07 and re.search(r"[=∑∫√±×÷λθασμΔ∇]|\\frac|\(\d+\)", (ocr_text or pdf_text)):
            kind = "equation"
        else:
            kind = "passage"

        page_text = re.sub(r"\n{3,}", "\n\n", (pg.get_text("text") or "").strip())[:3200]
        return {
            "img": img_name,
            "page": page_num,
            "bbox": [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)],
            "kind": kind,
            "caption": caption,
            "pdf_text": pdf_text[:2800],
            "ocr_text": ocr_text[:2800],
            "page_text": page_text,
            "has_visual": has_img or n_drawings >= 6,
        }
    finally:
        doc.close()


def pdf_meta_only(pdf_path: Path) -> tuple[int, list[list[float]]]:
    """Quick (page_count, page_sizes) probe for an auxiliary source.pdf (e.g. arXiv HTML + PDF pair)."""
    try:
        fitz = _pymupdf()
        doc = fitz.open(str(pdf_path))
        try:
            sizes = [[round(float(pg.rect.width), 1), round(float(pg.rect.height), 1)] for pg in doc]
            return len(doc), sizes
        finally:
            doc.close()
    except Exception:
        try:
            from pypdf import PdfReader  # type: ignore
            r = PdfReader(str(pdf_path))
            sizes = [[round(float(pg.mediabox.width), 1), round(float(pg.mediabox.height), 1)] for pg in r.pages]
            return len(r.pages), sizes
        except Exception:
            return 0, []


# ---------------------------------------------------------------- DOCX / PPTX / LaTeX / Markdown


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def extract_docx(path: Path, assets_dir: Path | None = None, title_hint: str = "") -> dict:
    """Extract headings, paragraphs, tables, AND embedded figures from a .docx file."""
    fig_map: dict[int, dict] = {}
    fig_idx = 0
    parts: list[str] = []
    doc_title = ""

    with zipfile.ZipFile(path) as z:
        # Map relationship IDs -> media paths
        rels: dict[str, str] = {}
        if "word/_rels/document.xml.rels" in z.namelist():
            rroot = ET.fromstring(z.read("word/_rels/document.xml.rels"))
            for rel in rroot:
                rid = rel.attrib.get("Id")
                tgt = rel.attrib.get("Target") or ""
                if rid and tgt:
                    rels[rid] = "word/" + tgt.lstrip("/") if not tgt.startswith("word/") else tgt

        root = ET.fromstring(z.read("word/document.xml"))
        body = root.find(f"{_W}body")
        for el in (body if body is not None else []):
            if el.tag == f"{_W}p":
                # Check heading style
                pstyle = ""
                ppr = el.find(f"{_W}pPr")
                if ppr is not None:
                    ps = ppr.find(f"{_W}pStyle")
                    if ps is not None:
                        pstyle = ps.attrib.get(f"{_W}val", "")
                text = "".join(x.text or "" for x in el.iter(f"{_W}t")).strip()
                if text:
                    if pstyle.lower() == "title" and not doc_title:
                        doc_title = text
                    elif re.match(r"heading\s*1\b", pstyle, re.I):
                        parts.append(f"## {text}")
                    elif re.match(r"heading\s*[2-6]\b", pstyle, re.I):
                        parts.append(f"### {text}")
                    else:
                        parts.append(text)
                # Extract embedded images in this paragraph
                if assets_dir is not None and fig_idx < MAX_FIGURES:
                    for blip in el.iter(f"{_A}blip"):
                        rid = blip.attrib.get(f"{_R}embed")
                        mpath = rels.get(rid or "")
                        if not mpath or mpath not in z.namelist():
                            continue
                        raw = z.read(mpath)
                        ext = _detect_img_ext(raw, mpath)
                        if not ext or len(raw) < 1000:
                            continue
                        w, h = _image_dims(raw) if ext != ".svg" else (0, 0)
                        if w and h and (w < 85 or h < 55):
                            continue
                        assets_dir.mkdir(parents=True, exist_ok=True)
                        fname = f"fig_doc_{fig_idx:02d}{ext}"
                        atomic_write_bytes(assets_dir / fname, _sanitize_svg(raw) if ext == ".svg" else raw)
                        fig_map[fig_idx] = {"img": fname, "caption": "", "width": w, "height": h}
                        parts.append(f"[[SABHA_FIG:{fig_idx}]]")
                        fig_idx += 1
            elif el.tag == f"{_W}tbl":
                rows = []
                for tr in el.iter(f"{_W}tr"):
                    rows.append([" ".join("".join(x.text or "" for x in tc.iter(f"{_W}t")).split()) for tc in tr.iter(f"{_W}tc")])
                if rows:
                    parts.append("\n".join("| " + " | ".join(r) + " |" for r in rows))

    return _finalize_from_body("\n\n".join(parts), title=doc_title or title_hint or path.stem, fig_map=fig_map)


def extract_pptx(path: Path, assets_dir: Path | None = None, title_hint: str = "") -> dict:
    """Extract slide titles, bullets, AND embedded images from a .pptx deck."""
    fig_map: dict[int, dict] = {}
    fig_idx = 0
    parts: list[str] = []
    deck_title = ""

    with zipfile.ZipFile(path) as z:
        slides = sorted(
            (n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.findall(r"\d+", n)[-1]),
        )
        for sidx, sname in enumerate(slides, 1):
            root = ET.fromstring(z.read(sname))
            texts = [t.strip() for t in (x.text or "" for x in root.iter(f"{_A}t")) if t.strip()]
            stitle = texts[0][:90] if texts else f"Slide {sidx}"
            if sidx == 1 and texts and not deck_title:
                deck_title = stitle
            parts.append(f"## Slide {sidx}: {stitle}")
            if len(texts) > 1:
                parts.append("\n\n".join(texts[1:]))
            rels_name = f"ppt/slides/_rels/{Path(sname).name}.rels"
            if assets_dir is not None and fig_idx < MAX_FIGURES and rels_name in z.namelist():
                rels = {}
                for rel in ET.fromstring(z.read(rels_name)):
                    rid = rel.attrib.get("Id")
                    tgt = rel.attrib.get("Target") or ""
                    if rid and "../media/" in tgt:
                        rels[rid] = "ppt/media/" + tgt.split("../media/", 1)[1]
                for blip in root.iter(f"{_A}blip"):
                    rid = blip.attrib.get(f"{_R}embed")
                    mpath = rels.get(rid or "")
                    if not mpath or mpath not in z.namelist():
                        continue
                    raw = z.read(mpath)
                    ext = _detect_img_ext(raw, mpath)
                    if not ext or len(raw) < 1000:
                        continue
                    w, h = _image_dims(raw) if ext != ".svg" else (0, 0)
                    if w and h and (w < 85 or h < 55):
                        continue
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    fname = f"fig_s{sidx}_{fig_idx:02d}{ext}"
                    atomic_write_bytes(assets_dir / fname, _sanitize_svg(raw) if ext == ".svg" else raw)
                    fig_map[fig_idx] = {"img": fname, "caption": f"Slide {sidx}: {stitle}", "width": w, "height": h}
                    parts.append(f"[[SABHA_FIG:{fig_idx}]]")
                    fig_idx += 1

    return _finalize_from_body("\n\n".join(parts), title=deck_title or title_hint or path.stem, fig_map=fig_map)


def extract_latex(text: str, title_hint: str = "") -> dict:
    """Convert raw LaTeX paper source into clean structured sections with math preserved."""
    s = re.sub(r"(?m)(?<!\\)%.*$", "", text)
    m_title = re.search(r"\\title\{([^}]+)\}", s)
    title = re.sub(r"\s+", " ", m_title.group(1)).strip() if m_title else title_hint
    m_abs = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", s, re.S)
    abstract = re.sub(r"\s+", " ", m_abs.group(1)).strip() if m_abs else ""
    if "\\begin{document}" in s:
        s = s.split("\\begin{document}", 1)[1]
    if "\\end{document}" in s:
        s = s.split("\\end{document}", 1)[0]
    s = re.sub(r"\\begin\{abstract\}.*?\\end\{abstract\}", "", s, flags=re.S)
    s = re.sub(r"\\section\*?\{([^}]+)\}", r"\n\n## \1\n\n", s)
    s = re.sub(r"\\subsection\*?\{([^}]+)\}", r"\n\n### \1\n\n", s)
    s = re.sub(r"\\subsubsection\*?\{([^}]+)\}", r"\n\n#### \1\n\n", s)
    s = re.sub(r"\\(?:maketitle|tableofcontents|newpage|clearpage|noindent)\b", "", s)
    s = re.sub(r"\\(?:label|ref|cite[a-z]*)\{[^}]*\}", "", s)
    s = re.sub(r"\\(?:textbf|textit|emph|texttt)\{([^}]*)\}", r"\1", s)
    return _finalize_from_body(webtools.tidy(s), title=title, abstract=abstract)


def extract_markdown_or_text(text: str, assets_dir: Path | None = None, title_hint: str = "", url: str = "") -> dict:
    """Extract Markdown/plain text, also fetching remote ![caption](https://...) images if present."""
    figs: list[dict] = []

    def _repl_img(m):
        idx = len(figs)
        figs.append({"src": m.group(2).strip(), "alt": m.group(1).strip(), "caption": m.group(1).strip()})
        return f"\n\n[[SABHA_FIG:{idx}]]\n\n"

    body = re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", _repl_img, text)
    fig_map = _download_html_figures(figs, assets_dir) if figs else {}
    return _finalize_from_body(webtools.tidy(body), title=title_hint, url=url, fig_map=fig_map)


# ---------------------------------------------------------------- unified holistic entry point


def ingest_study_document(
    study_dir: Path,
    *,
    source: str = "",
    text: str = "",
    file_path: Path | None = None,
    filename: str = "",
    api: bool = True,
) -> dict:
    """Ingest ANY study input into structured paper JSON + extracted assets + optional source.pdf.

    Returns: {title, authors, url, abstract, sections, paras, has_pdf, page_count, page_sizes, source_kind, filename}
    """
    study_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = study_dir / "assets"
    pdf_dest = study_dir / "source.pdf"

    # 1) Local / uploaded / Drive file
    if file_path is not None:
        fname = filename or file_path.name
        ext = Path(fname).suffix.lower()
        title_hint = Path(fname).stem.replace("_", " ").replace("-", " ").strip()
        if ext == ".pdf" or (file_path.is_file() and file_path.read_bytes()[:5] == b"%PDF-"):
            if file_path.resolve() != pdf_dest.resolve():
                shutil.copy2(file_path, pdf_dest)
            out = extract_pdf(pdf_dest, assets_dir, title_hint=title_hint)
            out.update(source_kind="pdf", filename=fname)
            return out
        if ext == ".docx":
            out = extract_docx(file_path, assets_dir, title_hint=title_hint)
            out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="docx", filename=fname)
            return out
        if ext == ".pptx":
            out = extract_pptx(file_path, assets_dir, title_hint=title_hint)
            out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="pptx", filename=fname)
            return out
        raw_text = file_path.read_text("utf-8", errors="replace")
        if ext in (".html", ".htm"):
            out = extract_html(raw_text, assets_dir=assets_dir, title_hint=title_hint)
            out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="html", filename=fname)
            return out
        if ext == ".tex":
            out = extract_latex(raw_text, title_hint=title_hint)
            out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="tex", filename=fname)
            return out
        out = extract_markdown_or_text(raw_text, assets_dir=assets_dir, title_hint=title_hint)
        out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="text", filename=fname)
        return out

    # 2) Pasted text / Markdown / LaTeX
    if text.strip():
        if "\\begin{document}" in text or "\\section{" in text:
            out = extract_latex(text, title_hint=source.strip())
        else:
            out = extract_markdown_or_text(
                text, assets_dir=assets_dir,
                url=source if re.match(r"^https?://", source) else "",
            )
        out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="text", filename="")
        return out

    # 3) URL or arXiv ID
    src = (source or "").strip()
    if not src:
        raise webtools.WebError("give an arXiv id, a paper/article link, a PDF/doc file, or pasted text")

    m = webtools.ARXIV_ID.search(src)
    is_arxiv = bool(m) and ("arxiv" in src.lower() or webtools.ARXIV_ID.fullmatch(src) is not None)
    if is_arxiv:
        aid = m.group(1) + (m.group(2) or "")
        abs_url = f"https://arxiv.org/abs/{aid}"
        meta = {"title": "", "authors": [], "abstract": ""}
        if api:
            try:
                hits = webtools._arxiv({"id_list": aid})
                if hits and hits[0].get("title"):
                    meta.update(title=hits[0]["title"], authors=hits[0]["authors"], abstract=hits[0]["abstract"])
            except webtools.WebError:
                pass

        # Download original PDF alongside so Original Paper View ALWAYS works for arXiv too
        pdf_ok = False
        try:
            pdf_raw, _, _ = webtools.fetch(f"https://arxiv.org/pdf/{aid}", timeout=40, max_bytes=MAX_UPLOAD_BYTES)
            if pdf_raw[:5] == b"%PDF-":
                atomic_write_bytes(pdf_dest, pdf_raw)
                pdf_ok = True
        except webtools.WebError:
            pass

        # Prefer direct PDF extraction when PDF + PyMuPDF are available so every paragraph, equation,
        # and figure has exact page numbers & normalized bounding boxes on the real arXiv PDF!
        if pdf_ok:
            try:
                _pymupdf()
                out = extract_pdf(pdf_dest, assets_dir, title_hint=meta["title"] or aid, authors_hint=meta["authors"], url=abs_url)
                if meta["title"]:
                    out["title"] = meta["title"]
                if meta["authors"]:
                    out["authors"] = meta["authors"][:16]
                if meta["abstract"]:
                    out["abstract"] = meta["abstract"][:3000]
                out.update(source_kind="arxiv", filename=f"{aid}.pdf")
                return out
            except Exception:
                pass

        # Fallback: arXiv HTML (clean KaTeX math + HTML figures, with auxiliary PDF if present)
        try:
            html_url = f"https://arxiv.org/html/{aid}"
            raw_h, _, final_h = webtools.fetch(html_url, timeout=30, max_bytes=16_000_000)
            html_str = raw_h.decode("utf-8", "replace")
            if len(html_str) > 3000 and "ltx_document" in html_str:
                out = extract_html(
                    html_str, base_url=final_h, assets_dir=assets_dir,
                    title_hint=meta["title"], authors=meta["authors"], abstract=meta["abstract"],
                )
                out["url"] = abs_url
                if meta["title"]:
                    out["title"] = meta["title"]
                if meta["authors"]:
                    out["authors"] = meta["authors"][:16]
                if meta["abstract"]:
                    out["abstract"] = meta["abstract"][:3000]
                pcount, psizes = pdf_meta_only(pdf_dest) if pdf_ok else (0, [])
                out.update(has_pdf=pdf_ok, page_count=pcount, page_sizes=psizes, source_kind="arxiv", filename=f"{aid}.pdf" if pdf_ok else "")
                return out
        except webtools.WebError:
            pass

        # Last-resort pypdf fallback from the downloaded arXiv PDF
        if pdf_ok:
            out = extract_pdf(pdf_dest, assets_dir, title_hint=meta["title"] or aid, authors_hint=meta["authors"], url=abs_url)
            if meta["title"]:
                out["title"] = meta["title"]
            if meta["authors"]:
                out["authors"] = meta["authors"][:16]
            if meta["abstract"]:
                out["abstract"] = meta["abstract"][:3000]
            out.update(source_kind="arxiv", filename=f"{aid}.pdf")
            return out
        raise webtools.WebError(f"could not fetch arXiv paper {aid}")

    # Direct PDF URL or arbitrary web article / research blog URL
    url = src if re.match(r"^https?://", src, re.I) else "https://" + src
    raw, ctype, final = webtools.fetch(url, timeout=40, max_bytes=MAX_UPLOAD_BYTES)
    if raw[:5] == b"%PDF-" or "pdf" in ctype.lower():
        atomic_write_bytes(pdf_dest, raw)
        fname = os.path.basename(urllib.parse.urlparse(final).path) or "document.pdf"
        out = extract_pdf(pdf_dest, assets_dir, title_hint=Path(fname).stem, url=final)
        out.update(source_kind="pdf_url", filename=fname)
        return out
    if "html" in ctype.lower() or raw.lstrip()[:1] == b"<":
        out = extract_html(raw.decode("utf-8", "replace"), base_url=final, assets_dir=assets_dir)
        out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="web", filename="")
        return out
    out = extract_markdown_or_text(raw.decode("utf-8", "replace"), assets_dir=assets_dir, url=final)
    out.update(has_pdf=False, page_count=0, page_sizes=[], source_kind="web", filename="")
    return out
