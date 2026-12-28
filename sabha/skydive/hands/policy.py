"""Laptop-side hard safety rules and risky-action classification (docs/SKYDIVE.md 5.1 & 5.2).

Enforces:
- `url_allowed(url) -> (bool, reason)`: http/https/about:blank only; no credentials in URL;
  blocks loopback, private, link-local, reserved, multicast, unspecified IPv4 & IPv6 literals
  (including IPv4-mapped IPv6, 6to4/teredo, and decimal/octal/hex/shorthand IPv4 forms),
  `localhost`, `*.localhost`, `*.local`, `*.internal`, and user-configured deny domains.
- `classify(action, resolved, ctx) -> Decision(kind="allow"|"ask"|"block", reason)`:
  STOP latch, per-task action/time/repeat limits, URL hard rules, risky words (word-boundary,
  case-insensitive, English + es/fr/de/pt/hi + Kaggle/Colab), Enter/submit in chat/mail
  composers, password/cc-*/one-time-code fields, Luhn card numbers, API keys/tokens,
  first navigation to sensitive domains, and executable downloads.

Policy configuration lives in `<home>/.sabha-skydive/policy.json` (defaults created if missing).
"""

from __future__ import annotations

import ipaddress
import math
import re
import time
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from sabha.skydive.hands.config import atomic_write_json, default_config_dir, read_json_dict

DecisionKind = Literal["allow", "ask", "block"]


@dataclass(frozen=True)
class Decision:
    kind: DecisionKind
    reason: str = ""


@dataclass
class PolicyContext:
    """Mutable per-task state consulted by `classify`."""

    stopped: bool = False
    action_count: int = 0
    started_at: float = field(default_factory=time.time)
    recent_action_keys: list[str] = field(default_factory=list)
    visited_sensitive_domains: set[str] = field(default_factory=set)

    def record_action(self, action_key: str) -> None:
        self.action_count += 1
        self.recent_action_keys.append(action_key)
        if len(self.recent_action_keys) > 10:
            self.recent_action_keys = self.recent_action_keys[-10:]


# ------------------------------------------------------------------ defaults

DEFAULT_SENSITIVE_DOMAINS: tuple[str, ...] = (
    # Payments
    "paypal.com",
    "stripe.com",
    "wise.com",
    "venmo.com",
    "cash.app",
    "razorpay.com",
    "paytm.com",
    "phonepe.com",
    "squareup.com",
    "adyen.com",
    "klarna.com",
    "revolut.com",
    # Major banks & brokerages
    "chase.com",
    "bankofamerica.com",
    "wellsfargo.com",
    "citibank.com",
    "citi.com",
    "capitalone.com",
    "usbank.com",
    "hsbc.com",
    "barclays.co.uk",
    "hdfcbank.com",
    "icicibank.com",
    "sbi.co.in",
    "onlinesbi.sbi",
    "axisbank.com",
    "kotak.com",
    "americanexpress.com",
    "fidelity.com",
    "schwab.com",
    "vanguard.com",
    "interactivebrokers.com",
    # Government
    ".gov",
    ".gov.uk",
    ".gov.in",
    ".gov.au",
    ".gov.ca",
    ".gob.es",
    ".gouv.fr",
    # Crypto exchanges & wallets
    "coinbase.com",
    "binance.com",
    "binance.us",
    "kraken.com",
    "okx.com",
    "bybit.com",
    "gemini.com",
    "robinhood.com",
    "metamask.io",
    "phantom.app",
    "blockchain.com",
    "crypto.com",
    "kucoin.com",
    "bitfinex.com",
    "wazirx.com",
    "coindcx.com",
)

CHAT_MAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "mail.google.com",
        "chat.google.com",
        "messages.google.com",
        "outlook.live.com",
        "outlook.office.com",
        "outlook.office365.com",
        "mail.yahoo.com",
        "mail.proton.me",
        "mail.protonmail.com",
        "web.whatsapp.com",
        "slack.com",
        "app.slack.com",
        "discord.com",
        "teams.microsoft.com",
        "teams.live.com",
        "web.telegram.org",
        "messenger.com",
        "x.com",
        "twitter.com",
        "linkedin.com",
        "reddit.com",
        "instagram.com",
        "fastmail.com",
        "zoho.com",
    }
)

EXECUTABLE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".msi",
        ".bat",
        ".cmd",
        ".ps1",
        ".vbs",
        ".js",
        ".scr",
        ".jar",
        ".apk",
        ".dmg",
        ".pkg",
        ".com",
        ".lnk",
        ".hta",
        ".cpl",
        ".msc",
        ".reg",
        ".wsf",
        ".wsh",
        ".vbe",
        ".jse",
        ".psm1",
        ".psd1",
        ".msix",
        ".msixbundle",
        ".appx",
        ".appxbundle",
        ".appinstaller",
        ".iso",
        ".img",
        ".vhd",
        ".vhdx",
        ".scf",
        ".pif",
        ".application",
        ".gadget",
        ".chm",
        ".xll",
        ".url",
        ".library-ms",
        ".settingcontent-ms",
        ".sh",
        ".run",
        ".deb",
        ".rpm",
        ".appimage",
        ".command",
    }
)

# Risky words from docs/SKYDIVE.md 5.2 + es/fr/de/pt/hi translations + Kaggle/Colab specifics.
DEFAULT_RISKY_WORDS: tuple[str, ...] = (
    # English (SKYDIVE.md 5.2)
    "send",
    "submit",
    "post",
    "publish",
    "tweet",
    "reply",
    "pay",
    "purchase",
    "buy",
    "order",
    "checkout",
    "place order",
    "donate",
    "transfer",
    "withdraw",
    "delete",
    "remove",
    "erase",
    "discard",
    "archive all",
    "unsubscribe",
    "cancel subscription",
    "close account",
    "install",
    "uninstall",
    "authorize",
    "allow access",
    "grant",
    "accept invitation",
    "share",
    "invite",
    "make public",
    "confirm",
    "sign out",
    "log out",
    "logout",
    "reset",
    # Kaggle / Colab specific (SKYDIVE.md 5.2)
    "stop session",
    "factory reset",
    "delete notebook",
    "delete dataset",
    # Spanish (es)
    "enviar",
    "publicar",
    "responder",
    "pagar",
    "comprar",
    "pedir",
    "donar",
    "transferir",
    "retirar",
    "eliminar",
    "borrar",
    "suprimir",
    "descartar",
    "cancelar suscripción",
    "cancelar suscripcion",
    "cerrar cuenta",
    "instalar",
    "desinstalar",
    "autorizar",
    "permitir acceso",
    "compartir",
    "invitar",
    "hacer público",
    "hacer publico",
    "confirmar",
    "cerrar sesión",
    "cerrar sesion",
    "restablecer",
    # French (fr)
    "envoyer",
    "soumettre",
    "publier",
    "répondre",
    "repondre",
    "payer",
    "acheter",
    "commander",
    "donner",
    "transférer",
    "transferer",
    "virer",
    "retirer",
    "supprimer",
    "effacer",
    "jeter",
    "se désabonner",
    "se desabonner",
    "résilier",
    "resilier",
    "fermer le compte",
    "installer",
    "désinstaller",
    "desinstaller",
    "autoriser",
    "accorder",
    "partager",
    "inviter",
    "rendre public",
    "confirmer",
    "déconnexion",
    "deconnexion",
    "se déconnecter",
    "se deconnecter",
    "réinitialiser",
    "reinitialiser",
    # German (de)
    "senden",
    "absenden",
    "abschicken",
    "veröffentlichen",
    "veroeffentlichen",
    "antworten",
    "bezahlen",
    "zahlen",
    "kaufen",
    "bestellen",
    "spenden",
    "überweisen",
    "ueberweisen",
    "abheben",
    "löschen",
    "loeschen",
    "entfernen",
    "verwerfen",
    "abbestellen",
    "kündigen",
    "kuendigen",
    "konto schließen",
    "konto schliessen",
    "konto löschen",
    "installieren",
    "deinstallieren",
    "autorisieren",
    "zugriff erlauben",
    "teilen",
    "einladen",
    "öffentlich machen",
    "bestätigen",
    "bestaetigen",
    "abmelden",
    "zurücksetzen",
    "zuruecksetzen",
    # Portuguese (pt)
    "submeter",
    "encomendar",
    "fazer pedido",
    "doar",
    "sacar",
    "excluir",
    "apagar",
    "remover",
    "cancelar assinatura",
    "encerrar conta",
    "compartilhar",
    "convidar",
    "tornar público",
    "tornar publico",
    "sair",
    "redefinir",
    # Hindi (hi)
    "भेजें",
    "भेजो",
    "सबमिट",
    "जमा करें",
    "पोस्ट करें",
    "प्रकाशित करें",
    "उत्तर दें",
    "जवाब दें",
    "भुगतान करें",
    "भुगतान",
    "खरीदें",
    "ऑर्डर करें",
    "दान करें",
    "ट्रांसफर",
    "हटाएं",
    "मिटाएं",
    "डिलीट",
    "रद्द करें",
    "सदस्यता रद्द",
    "खाता बंद",
    "इंस्टॉल",
    "अनइंस्टॉल",
    "अनुमति दें",
    "साझा करें",
    "शेयर करें",
    "आमंत्रित करें",
    "पुष्टि करें",
    "लॉग आउट",
    "साइन आउट",
    "रीसेट",
)

# Word-char class that keeps Latin/Unicode letters & digits AND Devanagari combining marks together.
_WORD_CHAR = r"[\w\u0900-\u097f]"


# ------------------------------------------------------------------ Google account & app rules

GOOGLE_ACCOUNT_HOSTS: frozenset[str] = frozenset(
    {
        "myaccount.google.com",
        "accounts.google.com",
        "passwords.google.com",
        "pay.google.com",
        "payments.google.com",
        "admin.google.com",
        "takeout.google.com",
        "security.google.com",
    }
)

GOOGLE_ACCOUNT_REFUSAL_REASON = (
    "Google account pages are off-limits; if the Google session expired, the person must sign in "
    "again on the laptop with `python -m sabha.skydive.hands login agent --url https://accounts.google.com/`."
)

GOOGLE_GMAIL_HOSTS: frozenset[str] = frozenset({"mail.google.com"})
GOOGLE_GMAIL_REFUSAL_REASON = (
    'Gmail (mail.google.com) is off by default; set "allow_gmail": true in policy.json to allow it'
)


@dataclass(frozen=True)
class GoogleAppRule:
    """Table-driven approval rules for one Google web app."""

    name: str
    hosts: frozenset[str]
    ask_words: tuple[str, ...] = ()
    ask_word_reason: str = "{app}: '{word}' changes your data"
    ask_on_drag: str = ""
    ask_on_type_submit: str = ""
    ask_keys: frozenset[str] = frozenset()
    ask_key_reason: str = "{app}: pressing {key} can modify your data"
    ask_single_alnum_outside_text: str = ""
    settings_path_fragments: tuple[str, ...] = ()
    settings_actions: frozenset[str] = frozenset()
    settings_reason: str = "{app}: settings pages control sharing and account options"


GOOGLE_CALENDAR_ASK_WORDS: tuple[str, ...] = (
    "Save",
    "Delete",
    "Remove",
    "Trash",
    "Send",
    "Invite",
    "Add guests",
    "Yes",
    "No",
    "Maybe",
    "RSVP",
    "Restore",
    "Book",
    "Publish",
    "Share",
    "Change owner",
    "Unsubscribe",
    "Duplicate",
    "Accept",
    "Decline",
)

GOOGLE_APP_RULES: tuple[GoogleAppRule, ...] = (
    GoogleAppRule(
        name="Google Calendar",
        hosts=frozenset({"calendar.google.com"}),
        ask_words=GOOGLE_CALENDAR_ASK_WORDS,
        ask_word_reason="{app}: '{word}' changes your calendar",
        ask_on_drag="Google Calendar: dragging moves or resizes events on your calendar",
        ask_on_type_submit="Google Calendar: submitting text saves or creates an event on your calendar",
        ask_keys=frozenset({"enter", "return", "delete", "backspace"}),
        ask_key_reason="Google Calendar: pressing {key} can create, save, or delete events on your calendar",
        ask_single_alnum_outside_text=(
            "Google Calendar: shortcut '{key}' can create or modify events on your calendar"
        ),
        settings_path_fragments=("/settings",),
        settings_actions=frozenset({"click", "press", "type", "select"}),
        settings_reason="Google Calendar: settings pages control calendar and sharing settings",
    ),
)

_NON_TEXT_INPUT_TYPES: frozenset[str] = frozenset(
    {"button", "submit", "reset", "checkbox", "radio", "range", "color", "file", "hidden", "image"}
)
_TEXT_FIELD_ROLES: frozenset[str] = frozenset({"textbox", "searchbox", "combobox", "spinbutton"})


def _compile_word_patterns(phrases: Iterable[str]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    seen: set[str] = set()
    for phrase in phrases:
        label = phrase.strip()
        low = label.lower()
        if not low or low in seen:
            continue
        seen.add(low)
        escaped = r"\s+".join(re.escape(tok) for tok in label.split())
        rx = re.compile(rf"(?<!{_WORD_CHAR}){escaped}(?!{_WORD_CHAR})", re.IGNORECASE | re.UNICODE)
        compiled.append((label, rx))
    return tuple(compiled)


_GOOGLE_APP_WORD_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    rule.name: _compile_word_patterns(rule.ask_words) for rule in GOOGLE_APP_RULES
}


def _match_google_app_rule(domain: str) -> GoogleAppRule | None:
    if not domain:
        return None
    for rule in GOOGLE_APP_RULES:
        if _match_domain(domain, rule.hosts) is not None:
            return rule
    return None


def _is_text_field(target: dict[str, Any] | None, res: dict[str, Any] | None = None) -> bool:
    if not isinstance(target, dict) or not target:
        return False
    tag = str(target.get("tag") or "").lower()
    inp_type = str(target.get("type") or "").lower()
    role = str(target.get("role") or "").lower()
    if tag == "textarea":
        return True
    if tag == "input" and inp_type not in _NON_TEXT_INPUT_TYPES:
        return True
    if role in _TEXT_FIELD_ROLES:
        return True
    if target.get("in_composer") or (isinstance(res, dict) and res.get("in_composer")):
        return True
    if target.get("contenteditable") or target.get("is_contenteditable"):
        return True
    return False


def _match_google_app_words(rule: GoogleAppRule, target: dict[str, Any]) -> str | None:
    patterns = _GOOGLE_APP_WORD_PATTERNS.get(rule.name, ())
    if not patterns or not target:
        return None
    for key in ("name", "text", "aria-label", "aria_label"):
        val = target.get(key)
        if isinstance(val, str) and val:
            for label, rx in patterns:
                if rx.search(val):
                    return label
    return None


def _classify_google_app(
    kind: str,
    action: dict[str, Any],
    res: dict[str, Any],
    target: dict[str, Any],
    page_url: str,
    page_domain: str,
) -> Decision | None:
    rule = _match_google_app_rule(page_domain)
    if rule is None:
        return None

    page_path = ""
    if page_url:
        try:
            page_path = (urlsplit(page_url).path or "").lower()
        except ValueError:
            page_path = ""

    if (
        rule.settings_path_fragments
        and kind in rule.settings_actions
        and any(frag in page_path for frag in rule.settings_path_fragments)
    ):
        return Decision("ask", rule.settings_reason)

    if kind == "drag":
        if rule.ask_on_drag:
            return Decision("ask", rule.ask_on_drag)
        return None

    if kind == "type":
        if action.get("submit") and rule.ask_on_type_submit:
            return Decision("ask", rule.ask_on_type_submit)
        return None

    if kind == "click":
        word = _match_google_app_words(rule, target)
        if word:
            return Decision("ask", rule.ask_word_reason.format(app=rule.name, word=word))
        return None

    if kind == "press":
        keys = str(action.get("keys") or "").strip()
        parts = [p.strip() for p in keys.split("+") if p.strip()]
        if not parts:
            return None
        main = parts[-1]
        main_low = main.lower()
        mods = {p.lower() for p in parts[:-1]}

        if main_low in ("enter", "return"):
            word = _match_google_app_words(rule, target)
            if word:
                return Decision("ask", rule.ask_word_reason.format(app=rule.name, word=word))

        if main_low in rule.ask_keys:
            return Decision("ask", rule.ask_key_reason.format(app=rule.name, key=keys))

        if (
            rule.ask_single_alnum_outside_text
            and len(main) == 1
            and main.isalnum()
            and not (mods - {"shift"})
            and not _is_text_field(target, res)
        ):
            return Decision("ask", rule.ask_single_alnum_outside_text.format(app=rule.name, key=keys))

    return None

_SENSITIVE_AUTOCOMPLETE_EXACT = frozenset(
    {
        "one-time-code",
        "current-password",
        "new-password",
    }
)

_CHAT_COMPOSER_HINT_RE = re.compile(
    r"(?i)\b(chat|message|mail|email|reply|comment|dm|compose|tweet|post)\b"
)

# Secret / key patterns for typed text inspection.
_KNOWN_KEY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("OpenAI/Anthropic/Stripe key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}\b")),
    ("Stripe secret key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("HuggingFace token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

_HEX_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([0-9a-fA-F]{32,})(?![A-Za-z0-9])")
_B64_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/=_-])([A-Za-z0-9+/=_-]{36,})(?![A-Za-z0-9+/=_-])")
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[\s-]?){13,19}(?!\d)")


# ------------------------------------------------------------------ IP & URL helpers


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _parse_ipv4_part(part: str) -> int | None:
    if not part:
        return None
    low = part.lower()
    if low.startswith("0x"):
        digits = low[2:]
        if not digits or not all(c in "0123456789abcdef" for c in digits):
            return None
        return int(digits, 16)
    if len(low) > 1 and low.startswith("0"):
        if not all(c in "01234567" for c in low):
            return None
        return int(low, 8)
    if all(c in "0123456789" for c in low):
        return int(low, 10)
    return None


def _looks_like_numeric_ipv4(host: str) -> bool:
    """True when every dot-separated label looks numeric/hex/octal (including invalid octal like 08)."""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return False
    for p in parts:
        if not p:
            return False
        low = p.lower()
        if low.startswith("0x") and len(low) > 2 and all(c in "0123456789abcdef" for c in low[2:]):
            continue
        if all(c in "0123456789" for c in low):
            continue
        return False
    return True


def _parse_ip_literal(host: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address | None, str | None]:
    """Parse standard and non-standard IPv4/IPv6 literals.

    Returns `(ip_or_None, malformed_reason_or_None)`.
    """
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h:
        # IPv6 zone identifier (e.g. fe80::1%eth0 or %25eth0)
        return None, "IPv6 zone identifier is not allowed"

    # Standard IPv4 or IPv6
    try:
        return ipaddress.ip_address(h), None
    except ValueError:
        pass

    # Strip a single trailing dot for IPv4 forms like "127.0.0.1."
    stripped = h[:-1] if h.endswith(".") and not h.endswith("..") else h
    if not stripped:
        return None, None

    # WHATWG / inet_aton IPv4 forms: decimal, octal, hex, 1..4 parts
    parts = stripped.split(".")
    if 1 <= len(parts) <= 4:
        parsed_parts = [_parse_ipv4_part(p) for p in parts]
        if all(v is not None for v in parsed_parts):
            vals = [v for v in parsed_parts if v is not None]
            if len(vals) == 1:
                if 0 <= vals[0] <= 0xFFFFFFFF:
                    return ipaddress.IPv4Address(vals[0]), None
                return None, "malformed IPv4 literal"
            if len(vals) == 2:
                if vals[0] <= 0xFF and vals[1] <= 0xFFFFFF:
                    return ipaddress.IPv4Address((vals[0] << 24) | vals[1]), None
                return None, "malformed IPv4 literal"
            if len(vals) == 3:
                if vals[0] <= 0xFF and vals[1] <= 0xFF and vals[2] <= 0xFFFF:
                    return ipaddress.IPv4Address((vals[0] << 24) | (vals[1] << 16) | vals[2]), None
                return None, "malformed IPv4 literal"
            if len(vals) == 4:
                if all(v <= 0xFF for v in vals):
                    return ipaddress.IPv4Address(
                        (vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | vals[3]
                    ), None
                return None, "malformed IPv4 literal"
        elif _looks_like_numeric_ipv4(stripped):
            return None, "malformed IPv4 literal"

    return None, None


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Return a block reason if `ip` is loopback, private, link-local, reserved, multicast, or unspecified."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            inner = _is_forbidden_ip(ip.ipv4_mapped)
            if inner:
                return f"IPv4-mapped {inner}"
            # Even IPv4-mapped public addresses are non-standard and could evade rules; check global too.
            return None
        if ip.sixtofour is not None:
            inner = _is_forbidden_ip(ip.sixtofour)
            if inner:
                return f"6to4 {inner}"
        if ip.teredo is not None:
            for part in ip.teredo:
                inner = _is_forbidden_ip(part)
                if inner:
                    return f"teredo {inner}"
        # RFC 6052 well-known NAT64 prefix 64:ff9b::/96 embeds an IPv4 in low 32 bits
        if ip in ipaddress.IPv6Network("64:ff9b::/96"):
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            inner = _is_forbidden_ip(embedded)
            if inner:
                return f"NAT64 {inner}"

    if ip.is_loopback:
        return "loopback address"
    if ip.is_unspecified:
        return "unspecified address"
    if ip.is_link_local:
        return "link-local address"
    if ip.is_multicast:
        return "multicast address"
    if ip.is_private:
        return "private address"
    if ip.is_reserved:
        return "reserved address"
    if not ip.is_global:
        return "non-global address"
    return None


def _origin_of(url: str) -> str | None:
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    default_port = 80 if scheme == "http" else 443
    if port and port != default_port:
        return f"{scheme}://{netloc}:{port}"
    return f"{scheme}://{netloc}"


def _match_domain(host: str, patterns: Iterable[str]) -> str | None:
    """Return the matched pattern when `host` matches a domain or suffix rule."""
    h = host.lower().rstrip(".")
    if not h:
        return None
    for raw in patterns:
        pat = str(raw or "").strip().lower().rstrip(".")
        if not pat:
            continue
        if pat.startswith("*."):
            base = pat[2:]
            if h == base or h.endswith("." + base):
                return pat
        elif pat.startswith("."):
            # Suffix TLD/domain rule like ".gov" or ".gov.uk"
            if h.endswith(pat):
                return pat
        else:
            if h == pat or h.endswith("." + pat):
                return pat
    return None


def url_allowed(
    url: str,
    *,
    deny_domains: Iterable[str] = (),
    allow_origins: Collection[str] = (),
    is_main_frame: bool = True,
    allow_gmail: bool = False,
) -> tuple[bool, str]:
    """Hard URL check (SKYDIVE.md 5.1).

    `allow_origins` is an explicit per-instance override (intended for local test servers only);
    even allowed origins must still use http/https and carry no URL credentials.
    """
    if not isinstance(url, str):
        return False, "URL must be a string"
    cleaned = url.strip()
    if not cleaned:
        return False, "URL is empty"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in cleaned):
        return False, "URL contains control characters"
    if cleaned.lower() == "about:blank":
        return True, ""

    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False, "malformed URL"

    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"blocked URL scheme: {scheme or 'missing'}"

    if not parts.netloc:
        return False, "URL missing host"

    # Reject credentials in URL (including empty userinfo like http://@host).
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False, "credentials in URL are not allowed"

    # Validate port parses cleanly.
    try:
        _ = parts.port
    except ValueError:
        return False, "invalid port in URL"

    # Extract raw host from netloc (preserving brackets/non-standard forms before normalization).
    netloc = parts.netloc
    if netloc.startswith("["):
        end_bracket = netloc.find("]")
        if end_bracket < 0:
            return False, "malformed IPv6 host"
        raw_host = netloc[: end_bracket + 1]
    else:
        raw_host = netloc.split(":", 1)[0]

    host = (parts.hostname or "").lower()
    if not host:
        return False, "URL missing host"

    # Explicit per-instance test origin allowlist (exact scheme + host + port).
    if allow_origins:
        norm_origin = _origin_of(cleaned)
        allowed_norm = {_origin_of(o) for o in allow_origins}
        if norm_origin is not None and norm_origin in allowed_norm:
            denied = _match_domain(host, deny_domains)
            if denied:
                return False, f"domain {host!r} is in deny list ({denied})"
            return True, ""

    # Block local/internal hostnames (including trailing-dot variants).
    bare_host = host.rstrip(".")
    if (
        bare_host == "localhost"
        or bare_host.endswith(".localhost")
        or bare_host.endswith(".local")
        or bare_host.endswith(".internal")
    ):
        return False, f"blocked local/internal host: {bare_host}"

    # Check IP literals (standard IPv4/IPv6, IPv4-mapped, decimal/octal/hex/shorthand).
    ip, bad_ip_reason = _parse_ip_literal(raw_host)
    if bad_ip_reason:
        return False, f"blocked host: {bad_ip_reason}"
    if ip is not None:
        reason = _is_forbidden_ip(ip)
        if reason:
            return False, f"blocked {reason}: {ip}"

    # User deny list.
    denied = _match_domain(bare_host, deny_domains)
    if denied:
        return False, f"domain {bare_host!r} is in deny list ({denied})"

    # Google account pages & Gmail off-by-default (top-level / main frame only so cookie-rotation iframes work).
    if is_main_frame:
        if _match_domain(bare_host, GOOGLE_ACCOUNT_HOSTS) is not None:
            return False, GOOGLE_ACCOUNT_REFUSAL_REASON
        if not allow_gmail and _match_domain(bare_host, GOOGLE_GMAIL_HOSTS) is not None:
            return False, GOOGLE_GMAIL_REFUSAL_REASON

    return True, ""


# ------------------------------------------------------------------ sensitive data detectors


def luhn_valid(digits: str) -> bool:
    """Return True if `digits` (13..19 ASCII digits) passes the Luhn checksum."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    # Reject trivial all-zero or single-digit strings.
    if len(set(digits)) == 1:
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def looks_like_card_number(text: str) -> bool:
    """Detect a payment card number (13..19 digits with optional spaces/hyphens) passing Luhn."""
    if not text:
        return False
    for match in _CARD_CANDIDATE_RE.finditer(text):
        digits = re.sub(r"[\s-]", "", match.group(0))
        if luhn_valid(digits):
            return True
    return False


def looks_like_secret_token(text: str) -> str | None:
    """Return a short description when `text` looks like an API key, token, or high-entropy secret."""
    if not text:
        return None
    for label, pattern in _KNOWN_KEY_PATTERNS:
        if pattern.search(text):
            return label

    # Strip http(s) URLs before checking generic hex/base64 runs so long URL paths do not false-positive.
    without_urls = re.sub(r"https?://\S+", " ", text)

    for m in _HEX_TOKEN_RE.finditer(without_urls):
        tok = m.group(1)
        has_digit = any(c.isdigit() for c in tok)
        has_alpha = any(c.isalpha() for c in tok)
        if has_digit and has_alpha and _shannon_entropy(tok.lower()) >= 2.8:
            return "long hex key/token"

    for m in _B64_TOKEN_RE.finditer(without_urls):
        tok = m.group(1)
        # Require mixed character classes (upper + lower + digit, or base64 symbols +/=) and high entropy.
        has_upper = any("A" <= c <= "Z" for c in tok)
        has_lower = any("a" <= c <= "z" for c in tok)
        has_digit = any("0" <= c <= "9" for c in tok)
        has_b64_sym = any(c in "+/=" for c in tok)
        if ((has_upper and has_lower and has_digit) or (has_b64_sym and (has_upper or has_lower))) and (
            _shannon_entropy(tok) >= 3.8
        ):
            return "long base64/high-entropy token"

    return None


def _executable_ext(url: str) -> str | None:
    if not url:
        return None
    try:
        path = (urlsplit(url.strip()).path or "").lower()
    except ValueError:
        return None
    if not path or path.endswith("/"):
        return None
    for ext in EXECUTABLE_EXTENSIONS:
        if path.endswith(ext):
            return ext
    return None


def _is_enter_combo(keys: str) -> bool:
    parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    if not parts:
        return False
    main = parts[-1]
    if main not in ("enter", "return"):
        return False
    mods = set(parts[:-1])
    # Shift+Enter inserts a newline in chat/mail composers rather than sending.
    if mods == {"shift"}:
        return False
    return True


def _action_signature(action: dict[str, Any]) -> str:
    """Stable key for identical-action repeat detection (SKYDIVE.md 5.1)."""
    filtered = {k: v for k, v in action.items() if k != "element"}
    # Avoid leaking password text in signatures if ever inspected; hash would also work.
    return str(sorted(filtered.items()))


# ------------------------------------------------------------------ Policy class


class Policy:
    """Laptop-side policy engine backed by `<home>/.sabha-skydive/policy.json`."""

    def __init__(
        self,
        *,
        deny_domains: Iterable[str] = (),
        sensitive_domains: Iterable[str] = DEFAULT_SENSITIVE_DOMAINS,
        extra_risky_words: Iterable[str] = (),
        max_actions_per_task: int = 150,
        max_task_minutes: float = 90.0,
        max_identical_actions: int = 3,
        allow_gmail: bool = False,
        stopped: bool = False,
        path: Path | None = None,
    ) -> None:
        self.path = path
        self.deny_domains: list[str] = [str(d).strip().lower() for d in deny_domains if str(d).strip()]
        self.sensitive_domains: list[str] = [str(d).strip().lower() for d in sensitive_domains if str(d).strip()]
        self.extra_risky_words: list[str] = [str(w).strip() for w in extra_risky_words if str(w).strip()]
        self.max_actions_per_task = int(max_actions_per_task)
        self.max_task_minutes = float(max_task_minutes)
        self.max_identical_actions = int(max_identical_actions)
        self.allow_gmail = bool(allow_gmail)
        self.stopped = bool(stopped)
        self._risky_patterns: list[tuple[str, re.Pattern[str]]] = []
        self._compile_risky_words()

    def _compile_risky_words(self) -> None:
        seen: set[str] = set()
        patterns: list[tuple[str, re.Pattern[str]]] = []
        for phrase in (*DEFAULT_RISKY_WORDS, *self.extra_risky_words):
            norm = phrase.strip().lower()
            if not norm or norm in seen:
                continue
            seen.add(norm)
            # Match multi-word phrases with flexible internal whitespace and strict word boundaries.
            escaped = r"\s+".join(re.escape(tok) for tok in norm.split())
            rx = re.compile(rf"(?<!{_WORD_CHAR}){escaped}(?!{_WORD_CHAR})", re.IGNORECASE | re.UNICODE)
            patterns.append((norm, rx))
        self._risky_patterns = patterns

    def to_dict(self) -> dict[str, Any]:
        return {
            "deny_domains": list(self.deny_domains),
            "sensitive_domains": list(self.sensitive_domains),
            "extra_risky_words": list(self.extra_risky_words),
            "max_actions_per_task": self.max_actions_per_task,
            "max_task_minutes": self.max_task_minutes,
            "max_identical_actions": self.max_identical_actions,
            "allow_gmail": self.allow_gmail,
        }

    def save(self, path: Path | None = None) -> None:
        target = path or self.path
        if target is None:
            target = default_config_dir() / "policy.json"
        self.path = target
        atomic_write_json(target, self.to_dict())

    @classmethod
    def load(cls, path: Path | None = None, *, create: bool = True, stopped: bool = False) -> Policy:
        target = (path or (default_config_dir() / "policy.json")).resolve()
        if not target.is_file():
            pol = cls(path=target, stopped=stopped)
            if create:
                pol.save(target)
            return pol
        raw = read_json_dict(target)
        deny = raw.get("deny_domains")
        sens = raw.get("sensitive_domains")
        extra = raw.get("extra_risky_words")
        max_actions = int(raw.get("max_actions_per_task", 150))
        max_minutes = float(raw.get("max_task_minutes", 90.0))
        # Files written before long tasks hold the old defaults (60 actions, 30 min); lift exactly
        # that pair to the new ones so the laptop does not stop a task the box still allows.
        if max_actions == 60 and max_minutes == 30.0:
            max_actions, max_minutes = 150, 90.0
        pol = cls(
            deny_domains=deny if isinstance(deny, list) else (),
            sensitive_domains=sens if isinstance(sens, list) else DEFAULT_SENSITIVE_DOMAINS,
            extra_risky_words=extra if isinstance(extra, list) else (),
            max_actions_per_task=max_actions,
            max_task_minutes=max_minutes,
            max_identical_actions=int(raw.get("max_identical_actions", 3)),
            allow_gmail=bool(raw.get("allow_gmail", False)),
            stopped=stopped,
            path=target,
        )
        return pol

    def url_allowed(
        self,
        url: str,
        *,
        allow_origins: Collection[str] = (),
        is_main_frame: bool = True,
    ) -> tuple[bool, str]:
        return url_allowed(
            url,
            deny_domains=self.deny_domains,
            allow_origins=allow_origins,
            is_main_frame=is_main_frame,
            allow_gmail=self.allow_gmail,
        )

    def match_risky_word(self, text: str | None) -> str | None:
        if not text:
            return None
        for phrase, rx in self._risky_patterns:
            if rx.search(text):
                return phrase
        return None

    def match_sensitive_domain(self, url_or_domain: str) -> str | None:
        if not url_or_domain:
            return None
        if "://" in url_or_domain:
            try:
                host = (urlsplit(url_or_domain).hostname or "").lower()
            except ValueError:
                return None
        else:
            host = url_or_domain.strip().lower()
        return _match_domain(host, self.sensitive_domains)

    def classify(
        self,
        action: dict[str, Any],
        resolved: dict[str, Any] | None = None,
        ctx: PolicyContext | dict[str, Any] | None = None,
        *,
        allow_origins: Collection[str] = (),
    ) -> Decision:
        """Classify one action before execution (docs/SKYDIVE.md 5.1 & 5.2)."""
        # Normalize ctx.
        if isinstance(ctx, dict):
            ctx_stopped = bool(ctx.get("stopped", False))
            action_count = int(ctx.get("action_count", 0))
            started_at = float(ctx.get("started_at", time.time()))
            recent_keys = list(ctx.get("recent_action_keys") or ())
            visited_sensitive = set(ctx.get("visited_sensitive_domains") or ())
        elif isinstance(ctx, PolicyContext):
            ctx_stopped = ctx.stopped
            action_count = ctx.action_count
            started_at = ctx.started_at
            recent_keys = ctx.recent_action_keys
            visited_sensitive = ctx.visited_sensitive_domains
        else:
            ctx_stopped = False
            action_count = 0
            started_at = time.time()
            recent_keys = []
            visited_sensitive = set()

        # 1. STOP latch blocks everything.
        if self.stopped or ctx_stopped:
            return Decision("block", "STOP is active")

        if not isinstance(action, dict) or not action.get("kind"):
            return Decision("block", "malformed action")

        kind = str(action["kind"])
        if kind == "select_option":
            kind = "select"

        # 2. Per-task hard budgets (SKYDIVE.md 5.1).
        if self.max_actions_per_task > 0 and action_count >= self.max_actions_per_task:
            return Decision("block", f"task action limit reached ({self.max_actions_per_task})")
        if self.max_task_minutes > 0 and (time.time() - started_at) > self.max_task_minutes * 60.0:
            return Decision("block", f"task time limit reached ({self.max_task_minutes:g} min)")
        if self.max_identical_actions > 0 and len(recent_keys) >= self.max_identical_actions:
            sig = _action_signature(action)
            if all(k == sig for k in recent_keys[-self.max_identical_actions :]):
                return Decision("block", f"too many identical actions in a row ({self.max_identical_actions})")

        res = resolved if isinstance(resolved, dict) else {}
        target = res.get("target") if isinstance(res.get("target"), dict) else {}
        page_url = str(res.get("url") or "")
        page_domain = str(res.get("domain") or "").lower()
        if not page_domain and page_url:
            try:
                page_domain = (urlsplit(page_url).hostname or "").lower()
            except ValueError:
                page_domain = ""

        # 3. Navigation & new_tab hard URL rules, executable downloads, sensitive domains.
        if kind in ("navigate", "new_tab"):
            nav_url = str(action.get("url") or "")
            ok, reason = self.url_allowed(nav_url, allow_origins=allow_origins)
            if not ok:
                return Decision("block", reason)
            ext = _executable_ext(nav_url)
            if ext:
                return Decision("ask", f"executable download ({ext})")
            sens = self.match_sensitive_domain(nav_url)
            if sens:
                nav_host = (urlsplit(nav_url).hostname or "").lower()
                if nav_host not in visited_sensitive and sens not in visited_sensitive:
                    return Decision("ask", f"first navigation to sensitive domain '{nav_host}'")
            return Decision("allow", "")

        # 4. Typing checks: sensitive fields (password, cc-*, one-time-code), Luhn cards, API keys/tokens.
        if kind == "type":
            field_reason = _sensitive_field_reason(target)
            if field_reason:
                return Decision("ask", field_reason)
            typed_text = str(action.get("text") or "")
            if looks_like_card_number(typed_text):
                return Decision("ask", "text looks like a payment card number")
            tok_kind = looks_like_secret_token(typed_text)
            if tok_kind:
                return Decision("ask", f"text looks like a {tok_kind}")

            google_dec = _classify_google_app(kind, action, res, target, page_url, page_domain)
            if google_dec is not None:
                return google_dec

            if action.get("submit"):
                submit_dec = self._classify_enter_or_submit(res, target, page_url, page_domain, explicit_submit=True)
                if submit_dec is not None:
                    return submit_dec
            return Decision("allow", "")

        # 5. Pressing keys: Google app rules, then Enter/Return composer/target/submit checks.
        if kind == "press":
            google_dec = _classify_google_app(kind, action, res, target, page_url, page_domain)
            if google_dec is not None:
                return google_dec
            keys = str(action.get("keys") or "")
            if _is_enter_combo(keys):
                submit_dec = self._classify_enter_or_submit(res, target, page_url, page_domain, explicit_submit=False)
                if submit_dec is not None:
                    return submit_dec
            return Decision("allow", "")

        # 6. Click: check executable href, sensitive link destination, Google app rules, and risky words on target.
        if kind == "click":
            href = str(target.get("href") or "")
            if href:
                ext = _executable_ext(href)
                if ext:
                    return Decision("ask", f"executable download ({ext})")
                # If clicking a link to a disallowed scheme or local/denied http(s) URL, block early.
                if href.startswith(("file:", "chrome:", "chrome-extension:", "devtools:", "view-source:")):
                    ok, reason = self.url_allowed(href, allow_origins=allow_origins)
                    if not ok:
                        return Decision("block", reason)
                if href.startswith(("http://", "https://")):
                    ok, reason = self.url_allowed(href, allow_origins=allow_origins)
                    if not ok:
                        return Decision("block", reason)
                    sens = self.match_sensitive_domain(href)
                    if sens:
                        href_host = (urlsplit(href).hostname or "").lower()
                        if (
                            href_host != page_domain
                            and href_host not in visited_sensitive
                            and sens not in visited_sensitive
                        ):
                            return Decision("ask", f"first navigation to sensitive domain '{href_host}'")

            google_dec = _classify_google_app(kind, action, res, target, page_url, page_domain)
            if google_dec is not None:
                return google_dec

            matched = self._match_target_risky_words(target)
            if matched:
                return Decision("ask", f"risky word '{matched}'")
            return Decision("allow", "")

        # 7. Other actions with Google app rules (e.g. drag on Google Calendar, select on settings).
        google_dec = _classify_google_app(kind, action, res, target, page_url, page_domain)
        if google_dec is not None:
            return google_dec

        return Decision("allow", "")

    def _match_target_risky_words(self, target: dict[str, Any]) -> str | None:
        for key in ("name", "text", "value", "aria-label", "aria_label", "title"):
            val = target.get(key)
            if isinstance(val, str) and val:
                hit = self.match_risky_word(val)
                if hit:
                    return hit
        return None

    def _classify_enter_or_submit(
        self,
        res: dict[str, Any],
        target: dict[str, Any],
        page_url: str,
        page_domain: str,
        *,
        explicit_submit: bool,
    ) -> Decision | None:
        # Check chat/mail composer submission.
        in_composer = bool(res.get("in_composer") or target.get("in_composer"))
        if in_composer:
            is_chat_mail = (
                _match_domain(page_domain, CHAT_MAIL_DOMAINS) is not None
                or _CHAT_COMPOSER_HINT_RE.search(page_url) is not None
                or _CHAT_COMPOSER_HINT_RE.search(str(target.get("name") or "")) is not None
                or _CHAT_COMPOSER_HINT_RE.search(str(target.get("aria-label") or target.get("aria_label") or "")) is not None
            )
            if is_chat_mail or explicit_submit:
                return Decision("ask", "submitting in chat/mail composer")

        # Check target fields and form submit text for risky words.
        hit = self._match_target_risky_words(target)
        if hit:
            return Decision("ask", f"risky word '{hit}'")

        form_submit = res.get("form_submit_text") or target.get("form_submit_text")
        if isinstance(form_submit, str) and form_submit:
            hit = self.match_risky_word(form_submit)
            if hit:
                return Decision("ask", f"risky word '{hit}' in form submit")
        return None


def _sensitive_field_reason(target: dict[str, Any]) -> str | None:
    if not target:
        return None
    if target.get("is_password") or str(target.get("type") or "").lower() == "password":
        return "typing into password field"
    ac_raw = str(target.get("autocomplete") or "").strip().lower()
    if ac_raw:
        for tok in ac_raw.split():
            if tok.startswith("cc-"):
                return f"typing into payment field (autocomplete={tok})"
            if tok in _SENSITIVE_AUTOCOMPLETE_EXACT:
                return f"typing into sensitive field (autocomplete={tok})"
    return None


def classify(
    action: dict[str, Any],
    resolved: dict[str, Any] | None = None,
    ctx: PolicyContext | dict[str, Any] | None = None,
    *,
    policy: Policy | None = None,
    allow_origins: Collection[str] = (),
) -> Decision:
    """Module-level convenience wrapper around `Policy.classify`."""
    pol = policy if policy is not None else Policy()
    return pol.classify(action, resolved, ctx, allow_origins=allow_origins)
