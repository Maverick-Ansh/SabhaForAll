"""Instant command grammar for Sabha Skydive hands (laptop side).

Adapted from Freefall's instant.py (MIT license, https://github.com/walidboulanouar/freefall)
and tailored to Skydive's Chrome action set (docs/SKYDIVE.md sections 4 & 6).

A console task that matches this grammar runs locally with no model call when no task is
running, passing through the exact same resolve -> policy -> local approval -> STOP ->
actions.jsonl path as a hub action. Anything that does not match returns None and goes to
the hub/model as before.

Supported grammar:
- scroll up|down [amount], page up|down, again / a little more (repeats last scroll within 15 s)
- back, forward, reload
- new tab, next tab, previous tab, close tab
- open <domain or url>
- zoom in|out|reset
- press <keys>
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from sabha.skydive.hands import keys as key_codec

REPEAT_WINDOW_S = 15.0
SCROLL_DEFAULT = 0.8
SCROLL_MIN = 0.25
SCROLL_MAX = 2.0
MAX_TEXT_LEN = 500

# Words/punctuation that signal a multi-step or prose task meant for the model.
_TASKY = re.compile(
    r"\b(?:and|then|into|onto|with|for|from|about|after|before|until|so|that|which|if|when|while)\b|[,;!?]",
    re.IGNORECASE,
)
_POLITE_PREFIX = re.compile(r"^(?:please\s+|can\s+you\s+|could\s+you\s+)+", re.IGNORECASE)
_POLITE_SUFFIX = re.compile(r"\s+please[.!]*$", re.IGNORECASE)

_NUM_WORDS: dict[str, float] = {
    "a": 1.0,
    "one": 1.0,
    "half": 0.5,
    "two": 2.0,
    "three": 3.0,
}

_SCROLL_RE = re.compile(
    r"^scroll\s+(up|down|left|right)(?:\s+(?:by\s+)?"
    r"(?:(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more)"
    r"|(half)(?:\s+(?:a|of\s+a))?\s+(?:page|screen)"
    r"|(a|one|two|three|\d+(?:\.\d+)?)(?:\s+(?:full|whole|entire))?\s+(?:page|screen)s?"
    r"|(\d+)\s*(?:px|pixels?)"
    r"|(\d+(?:\.\d+)?)))?$",
    re.IGNORECASE,
)
_PAGE_KEY_RE = re.compile(r"^page\s+(up|down)$", re.IGNORECASE)
_REPEAT_RE = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.IGNORECASE,
)
_BACK_RE = re.compile(r"^(?:go\s+)?back(?:\s+a\s+page)?$", re.IGNORECASE)
_FORWARD_RE = re.compile(r"^(?:go\s+)?forward(?:\s+a\s+page)?$", re.IGNORECASE)
_RELOAD_RE = re.compile(r"^(?:reload|refresh)(?:\s+(?:the|this)\s+page)?$", re.IGNORECASE)
_NEW_TAB_RE = re.compile(r"^(?:open\s+)?(?:a\s+)?new\s+tab$", re.IGNORECASE)
_NEXT_TAB_RE = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?next\s+tab$", re.IGNORECASE)
_PREV_TAB_RE = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(?:previous|prev)\s+tab$", re.IGNORECASE)
_CLOSE_TAB_RE = re.compile(r"^close\s+(?:this\s+|the\s+)?tab$", re.IGNORECASE)
_ZOOM_RE = re.compile(r"^(?:zoom\s+(in|out|reset)|reset\s+zoom|actual\s+size)$", re.IGNORECASE)
_OPEN_RE = re.compile(r"^(?:open|go\s+to|visit|navigate\s+to)\s+(\S+)$", re.IGNORECASE)
_PRESS_RE = re.compile(r"^press\s+(.+)$", re.IGNORECASE)

# Hostname with at least one dot (e.g. example.com, sub.site.co.uk:8080) or localhost or IPv4.
_DOMAIN_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,24})(?::\d{1,5})?$",
    re.IGNORECASE,
)
_IPV4_HOST_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?$")
_LOCALHOST_RE = re.compile(r"^localhost(?::\d{1,5})?$", re.IGNORECASE)
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)

# Common local file extensions so "open report.pdf" is not mistaken for a bare domain.
_NON_DOMAIN_EXTS = frozenset(
    {
        "pdf",
        "txt",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "ppt",
        "pptx",
        "csv",
        "png",
        "jpg",
        "jpeg",
        "gif",
        "webp",
        "svg",
        "mp3",
        "mp4",
        "wav",
        "mov",
        "zip",
        "tar",
        "gz",
        "rar",
        "7z",
        "json",
        "xml",
        "yaml",
        "yml",
        "toml",
        "ini",
        "cfg",
        "log",
        "md",
        "rst",
        "html",
        "htm",
        "css",
        "js",
        "ts",
        "tsx",
        "jsx",
        "py",
        "rb",
        "rs",
        "go",
        "java",
        "c",
        "cpp",
        "h",
        "sh",
        "bat",
        "cmd",
        "ps1",
        "exe",
        "msi",
        "dmg",
        "pkg",
        "apk",
        "deb",
        "rpm",
    }
)

# Friendly key aliases accepted by `press <keys>` and normalized for keys.key_events().
_KEY_ALIASES: dict[str, str] = {
    "ctrl": "Control",
    "control": "Control",
    "cmd": "Meta",
    "command": "Meta",
    "meta": "Meta",
    "win": "Meta",
    "super": "Meta",
    "alt": "Alt",
    "option": "Alt",
    "opt": "Alt",
    "shift": "Shift",
    "return": "Enter",
    "enter": "Enter",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "Space",
    "spacebar": "Space",
    "backspace": "Backspace",
    "bs": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "arrowup": "ArrowUp",
    "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft",
    "arrowright": "ArrowRight",
    "pageup": "PageUp",
    "pgup": "PageUp",
    "pagedown": "PageDown",
    "pgdn": "PageDown",
    "home": "Home",
    "end": "End",
}

_TWO_WORD_KEYS: dict[tuple[str, str], str] = {
    ("arrow", "up"): "ArrowUp",
    ("arrow", "down"): "ArrowDown",
    ("arrow", "left"): "ArrowLeft",
    ("arrow", "right"): "ArrowRight",
    ("page", "up"): "PageUp",
    ("page", "down"): "PageDown",
}


@dataclass(frozen=True)
class InstantMatch:
    """Result of matching an instant console command.

    `kind` is:
      - `"action"`: `action` is ready to run via resolve -> policy -> act.
      - `"next_tab"` / `"prev_tab"`: daemon resolves target tab id from `browser.tabs()`.
    """

    kind: str  # "action" | "next_tab" | "prev_tab"
    action: dict[str, Any] | None = None
    scroll: tuple[str, float] | None = None  # (direction, amount) recorded for "again"


def _clamp_scroll(amount: float) -> float:
    return max(SCROLL_MIN, min(SCROLL_MAX, round(float(amount), 2)))


def _parse_open_url(raw_token: str) -> str | None:
    """Parse `<domain or url>` for `open <target>`. Returns a URL string or None."""
    tok = raw_token.strip()
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
        tok = tok[1:-1].strip()
    if not tok or any(c.isspace() for c in tok):
        return None

    # Explicit scheme (http:, https:, file:, chrome:, javascript:, etc.) -> let policy.py decide!
    if _SCHEME_RE.match(tok):
        if tok.lower() == "about:blank":
            return "about:blank"
        parts = urlsplit(tok)
        scheme = (parts.scheme or "").lower()
        # Reject bogus scheme-like bare host:port such as "localhost:8080" or "example.com:8080"
        if scheme in ("http", "https"):
            if not parts.netloc:
                return None
            # Strip a single trailing sentence-ending period on URLs (e.g. "open https://example.com/path.")
            if tok.endswith(".") and not tok.endswith(".."):
                tok = tok[:-1]
            return tok
        # Non-http(s) explicit URL schemes (file://, chrome://, javascript:, data:, etc.)
        if "://" in tok or scheme in ("javascript", "data", "about", "view-source", "mailto"):
            return tok

    # Strip a single trailing sentence-ending period on bare host (e.g. "open example.com.")
    cleaned = tok[:-1] if tok.endswith(".") and not any(c in tok for c in "/?#") else tok
    if not cleaned:
        return None

    host_part = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    has_path = "/" in cleaned or "?" in cleaned or "#" in cleaned

    if _LOCALHOST_RE.match(host_part) or _IPV4_HOST_RE.match(host_part):
        return "http://" + cleaned

    m = _DOMAIN_HOST_RE.match(host_part)
    if m:
        tld = m.group(1).lower()
        # Avoid mistaking bare filenames like "open report.pdf" for domains.
        if not has_path and tld in _NON_DOMAIN_EXTS:
            return None
        return "https://" + cleaned

    return None


def _normalize_press_combo(rest: str) -> str | None:
    """Normalize `press <keys>` into a combo string accepted by `keys.key_events()`."""
    s = re.sub(r"^the\s+", "", rest.strip(), flags=re.IGNORECASE)
    s = re.sub(r"\s+(?:key|keys)$", "", s, flags=re.IGNORECASE).strip()
    if not s:
        return None

    # Preserve literal '+' key or modifier++ (e.g. "Control++" or "+"),
    # while rejecting malformed leading/trailing '+' like "Control+" or "+A".
    if s == "+":
        raw_tokens = ["+"]
    elif s.endswith("++"):
        prefix = s[:-2].strip()
        if not prefix or prefix.startswith("+") or prefix.endswith("+") or "++" in prefix:
            return None
        raw_tokens = [t for t in re.split(r"[\s+]+", prefix) if t] + ["+"]
    else:
        if s.startswith("+") or s.endswith("+") or "++" in s:
            return None
        raw_tokens = [t for t in re.split(r"[\s+]+", s) if t]

    if not raw_tokens or len(raw_tokens) > 6:
        return None

    # Collapse two-word key names like "arrow down" or "page up".
    tokens: list[str] = []
    i = 0
    while i < len(raw_tokens):
        if i + 1 < len(raw_tokens):
            pair = (raw_tokens[i].lower(), raw_tokens[i + 1].lower())
            if pair in _TWO_WORD_KEYS:
                tokens.append(_TWO_WORD_KEYS[pair])
                i += 2
                continue
        tokens.append(raw_tokens[i])
        i += 1

    if not tokens or len(tokens) > 5:
        return None

    norm: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low in _KEY_ALIASES:
            norm.append(_KEY_ALIASES[low])
        elif re.fullmatch(r"f(?:[1-9]|1\d|2[0-4])", low):
            norm.append(low.upper())
        elif len(tok) == 1 and tok.isprintable():
            norm.append(tok)
        else:
            return None

    combo = "+".join(norm)
    try:
        key_codec.key_events(combo)
    except ValueError:
        return None
    return combo


def match(
    text: str,
    *,
    last_scroll: tuple[float, str, float] | None = None,
    now: float | None = None,
    platform: str | None = None,
) -> InstantMatch | None:
    """Match a console task string against the instant command grammar.

    Args:
        text: raw text typed in the console.
        last_scroll: `(monotonic_ts, direction, amount)` of the last scroll command.
        now: current monotonic timestamp (required for `again` / `a little more`).
        platform: OS platform override (`"darwin"`, `"win32"`, `"linux"`). Defaults to `sys.platform`.

    Returns:
        An `InstantMatch` if matched, else `None` (send to hub/model as before).
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped or "\n" in stripped or "\r" in stripped or len(stripped) > MAX_TEXT_LEN:
        return None

    request = _POLITE_PREFIX.sub("", stripped)
    if m_suf := _POLITE_SUFFIX.search(request):
        request = request[: m_suf.start()].rstrip().removesuffix(",").strip()
    if not request:
        return None

    # Check `open <domain or url>` BEFORE stripping punctuation (URLs contain dots, ?, :, etc.).
    if m_open := _OPEN_RE.match(request):
        url = _parse_open_url(m_open.group(1))
        if url is not None:
            return InstantMatch(kind="action", action={"kind": "navigate", "url": url})
        return None

    # Strip trailing sentence punctuation for non-URL phrases.
    clean = request.rstrip(" .!").strip()
    if not clean:
        return None

    # Multi-step / prose phrases go to the model.
    if _TASKY.search(clean):
        return None

    # 1. Scroll commands
    if m_scroll := _SCROLL_RE.match(clean):
        direction = m_scroll.group(1).lower()
        word_amt, half_word, page_num, px_num, bare_num = (
            m_scroll.group(2),
            m_scroll.group(3),
            m_scroll.group(4),
            m_scroll.group(5),
            m_scroll.group(6),
        )
        if px_num:
            try:
                px = int(px_num)
            except ValueError:
                return None
            if not (1 <= px <= 5000):
                return None
            dx, dy = 0, 0
            if direction == "down":
                dy = px
            elif direction == "up":
                dy = -px
            elif direction == "right":
                dx = px
            else:
                dx = -px
            return InstantMatch(
                kind="action",
                action={"kind": "scroll", "dx": dx, "dy": dy},
                scroll=(direction, _clamp_scroll(px / 800.0)),
            )
        if word_amt:
            low_w = word_amt.lower()
            amount = 1.5 if "lot" in low_w else (SCROLL_DEFAULT if low_w == "more" else 0.35)
        elif half_word:
            amount = 0.5
        elif page_num:
            n = _NUM_WORDS.get(page_num.lower())
            if n is None:
                try:
                    n = float(page_num)
                except ValueError:
                    return None
            if not (0.0 < n <= 10.0):
                return None
            amount = 0.9 if n == 1.0 else n
        elif bare_num:
            try:
                n = float(bare_num)
            except ValueError:
                return None
            if not (0.0 < n <= 10.0):
                return None
            amount = n
        else:
            amount = SCROLL_DEFAULT
        clamped = _clamp_scroll(amount)
        return InstantMatch(
            kind="action",
            action={"kind": "scroll", "direction": direction, "amount": clamped},
            scroll=(direction, clamped),
        )

    if m_page := _PAGE_KEY_RE.match(clean):
        direction = m_page.group(1).lower()
        return InstantMatch(
            kind="action",
            action={"kind": "scroll", "direction": direction, "amount": 0.9},
            scroll=(direction, 0.9),
        )

    # 2. Repeat last scroll (`again` / `a little more`)
    if m_rep := _REPEAT_RE.match(clean):
        if last_scroll is None or now is None:
            return None
        ts, prev_dir, prev_amt = last_scroll
        if not (0.0 <= (now - ts) <= REPEAT_WINDOW_S):
            return None
        scale = 0.5 if m_rep.group(2) else 1.0
        clamped = _clamp_scroll(prev_amt * scale)
        return InstantMatch(
            kind="action",
            action={"kind": "scroll", "direction": prev_dir, "amount": clamped},
            scroll=(prev_dir, clamped),
        )

    # 3. Navigation history & reload
    if _BACK_RE.match(clean):
        return InstantMatch(kind="action", action={"kind": "back"})
    if _FORWARD_RE.match(clean):
        return InstantMatch(kind="action", action={"kind": "forward"})
    if _RELOAD_RE.match(clean):
        return InstantMatch(kind="action", action={"kind": "reload"})

    # 4. Tab commands
    if _NEW_TAB_RE.match(clean):
        return InstantMatch(kind="action", action={"kind": "new_tab", "url": "about:blank"})
    if _NEXT_TAB_RE.match(clean):
        return InstantMatch(kind="next_tab")
    if _PREV_TAB_RE.match(clean):
        return InstantMatch(kind="prev_tab")
    if _CLOSE_TAB_RE.match(clean):
        return InstantMatch(kind="action", action={"kind": "close_tab"})

    # 5. Zoom commands
    if m_zoom := _ZOOM_RE.match(clean):
        plat = sys.platform if platform is None else platform
        mod = "Meta" if plat == "darwin" else "Control"
        sub = (m_zoom.group(1) or "reset").lower()
        key = "=" if sub == "in" else ("-" if sub == "out" else "0")
        return InstantMatch(kind="action", action={"kind": "press", "keys": f"{mod}+{key}"})

    # 6. Explicit key press
    if m_press := _PRESS_RE.match(clean):
        combo = _normalize_press_combo(m_press.group(1))
        if combo is None:
            return None
        return InstantMatch(kind="action", action={"kind": "press", "keys": combo})

    return None
