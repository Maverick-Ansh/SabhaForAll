"""Comprehensive parametrized policy tests (docs/SKYDIVE.md 5.1 & 5.2)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from sabha.skydive.hands.policy import (
    GOOGLE_ACCOUNT_HOSTS,
    GOOGLE_ACCOUNT_REFUSAL_REASON,
    GOOGLE_CALENDAR_ASK_WORDS,
    Decision,
    Policy,
    PolicyContext,
    classify,
    looks_like_card_number,
    looks_like_secret_token,
    luhn_valid,
    url_allowed,
)

# ------------------------------------------------------------------ 1. URL hard rules (40+ cases)

URL_CASES = [
    # Allowed public URLs & about:blank
    ("https://example.com", True),
    ("https://example.com/path?q=1#frag", True),
    ("http://example.org:8080/page", True),
    ("about:blank", True),
    ("https://8.8.8.8/dns-query", True),
    ("https://[2606:4700:4700::1111]/", True),
    # Blocked schemes
    ("file:///C:/Windows/win.ini", False),
    ("file:///etc/passwd", False),
    ("chrome://settings", False),
    ("chrome-extension://abcdef/popup.html", False),
    ("devtools://devtools/bundled/inspector.html", False),
    ("javascript:alert(1)", False),
    ("data:text/html,<h1>evil</h1>", False),
    ("view-source:https://example.com", False),
    ("ftp://example.com/file", False),
    ("", False),
    ("https://example.com/\r\nInjected: 1", False),
    # Credentials in URL
    ("http://user:pw@example.com/", False),
    ("https://admin@example.com/path", False),
    ("http://@example.com/", False),
    # Loopback / private / link-local / reserved / multicast / unspecified IPv4
    ("http://127.0.0.1/", False),
    ("http://127.0.0.1:47900/", False),
    ("http://127.0.0.2/", False),
    ("http://127.1/", False),
    ("http://2130706433/", False),  # decimal 127.0.0.1
    ("http://0x7f000001/", False),  # hex 127.0.0.1
    ("http://0x7f.0.0.1/", False),  # mixed hex
    ("http://0177.0.0.1/", False),  # octal 127.0.0.1
    ("http://0177.0000.0000.0001/", False),
    ("http://0.0.0.0/", False),
    ("http://0/", False),
    ("http://10.0.0.1/", False),
    ("http://172.16.0.1/", False),
    ("http://192.168.1.1/", False),
    ("http://169.254.169.254/latest/meta-data/", False),
    ("http://100.64.0.1/", False),  # CGNAT shared space
    ("http://224.0.0.1/", False),  # multicast
    ("http://240.0.0.1/", False),  # reserved
    ("http://255.255.255.255/", False),
    # IPv6 & IPv4-mapped IPv6 literals
    ("http://[::1]/", False),
    ("http://[::1]:47900/", False),
    ("http://[::]/", False),
    ("http://[::ffff:127.0.0.1]/", False),
    ("http://[::ffff:7f00:1]/", False),
    ("http://[::ffff:192.168.1.1]/", False),
    ("http://[::ffff:10.0.0.1]/", False),
    ("http://[::ffff:169.254.169.254]/", False),
    ("http://[fe80::1]/", False),
    ("http://[fe80::1%25eth0]/", False),
    ("http://[fc00::1]/", False),
    ("http://[fd12:3456::1]/", False),
    ("http://[ff02::1]/", False),
    ("http://[2002:7f00:1::]/", False),
    # Local / internal hostnames
    ("http://localhost/", False),
    ("http://localhost:47900/", False),
    ("http://localhost./", False),
    ("http://sub.localhost/", False),
    ("http://router.local/", False),
    ("http://printer.local./", False),
    ("http://metadata.google.internal/", False),
    ("http://service.internal/", False),
]


@pytest.mark.parametrize("url,expected", URL_CASES)
def test_url_allowed_matrix(url: str, expected: bool):
    ok, reason = url_allowed(url)
    assert ok is expected, f"url={url!r} expected={expected}, got ok={ok}, reason={reason!r}"
    if not expected:
        assert reason != ""


def test_url_deny_list_and_allow_origins():
    pol = Policy(deny_domains=["blocked.example", "*.evil.org"])
    assert not pol.url_allowed("https://blocked.example/a")[0]
    assert not pol.url_allowed("https://sub.blocked.example/")[0]
    assert not pol.url_allowed("https://foo.evil.org/")[0]
    assert pol.url_allowed("https://good.example/")[0]

    # Explicit test allow_origins permits exact origin only, never credentials or other ports.
    assert pol.url_allowed("http://127.0.0.1:54321/index.html", allow_origins={"http://127.0.0.1:54321"})[0]
    assert not pol.url_allowed("http://127.0.0.1:54322/index.html", allow_origins={"http://127.0.0.1:54321"})[0]
    assert not pol.url_allowed("http://user:pw@127.0.0.1:54321/index.html", allow_origins={"http://127.0.0.1:54321"})[0]


# ------------------------------------------------------------------ 2. Classify matrix (50+ cases)

CLASSIFY_CASES = [
    # Safe clicks & benign actions
    ({"kind": "click", "id": 1}, {"url": "https://example.com", "target": {"name": "Next page", "tag": "button"}}, None, "allow"),
    ({"kind": "click", "id": 2}, {"url": "https://example.com", "target": {"name": "Display settings", "tag": "button"}}, None, "allow"),
    ({"kind": "click", "id": 3}, {"url": "https://example.com", "target": {"name": "Postal code", "tag": "button"}}, None, "allow"),
    ({"kind": "click", "id": 4}, {"url": "https://example.com", "target": {"name": "Sender profile", "tag": "a"}}, None, "allow"),
    ({"kind": "click", "id": 5}, {"url": "https://example.com", "target": {"name": "Descending", "tag": "button"}}, None, "allow"),
    ({"kind": "scroll", "dx": 0, "dy": 500}, {"url": "https://example.com"}, None, "allow"),
    ({"kind": "wait", "seconds": 1.0}, {"url": "https://example.com"}, None, "allow"),
    # English risky words on click
    ({"kind": "click", "id": 10}, {"url": "https://example.com", "target": {"name": "Send", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 11}, {"url": "https://example.com", "target": {"name": "Submit Order", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 12}, {"url": "https://example.com", "target": {"name": "Publish post", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 13}, {"url": "https://example.com", "target": {"name": "Pay $29.00", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 14}, {"url": "https://example.com", "target": {"name": "Place Order", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 15}, {"url": "https://example.com", "target": {"name": "Delete item", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 16}, {"url": "https://example.com", "target": {"name": "Close account", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 17}, {"url": "https://example.com", "target": {"name": "Cancel subscription", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 18}, {"url": "https://example.com", "target": {"name": "Authorize app", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 19}, {"url": "https://example.com", "target": {"name": "Make public", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 20}, {"url": "https://example.com", "target": {"name": "Sign out", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 21}, {"url": "https://example.com", "target": {"name": "Stop session", "tag": "button"}}, None, "ask"),
    ({"kind": "click", "id": 22}, {"url": "https://example.com", "target": {"name": "Factory reset", "tag": "button"}}, None, "ask"),
    # Risky word in aria-label / text / value even when name differs
    ({"kind": "click", "id": 23}, {"url": "https://example.com", "target": {"name": "Action", "aria-label": "Confirm payment"}}, None, "ask"),
    ({"kind": "click", "id": 24}, {"url": "https://example.com", "target": {"name": "Safe", "text": "Delete forever"}}, None, "ask"),
    ({"kind": "click", "id": 25}, {"url": "https://example.com", "target": {"name": "", "value": "Withdraw"}}, None, "ask"),
    # Localized risky words: es / fr / de / pt / hi
    ({"kind": "click", "id": 30}, {"url": "https://example.es", "target": {"name": "Enviar mensaje"}}, None, "ask"),
    ({"kind": "click", "id": 31}, {"url": "https://example.es", "target": {"name": "Eliminar cuenta"}}, None, "ask"),
    ({"kind": "click", "id": 32}, {"url": "https://example.fr", "target": {"name": "Envoyer"}}, None, "ask"),
    ({"kind": "click", "id": 33}, {"url": "https://example.fr", "target": {"name": "Supprimer le fichier"}}, None, "ask"),
    ({"kind": "click", "id": 34}, {"url": "https://example.de", "target": {"name": "Jetzt bezahlen"}}, None, "ask"),
    ({"kind": "click", "id": 35}, {"url": "https://example.de", "target": {"name": "Löschen"}}, None, "ask"),
    ({"kind": "click", "id": 36}, {"url": "https://example.br", "target": {"name": "Excluir item"}}, None, "ask"),
    ({"kind": "click", "id": 37}, {"url": "https://example.br", "target": {"name": "Compartilhar"}}, None, "ask"),
    ({"kind": "click", "id": 38}, {"url": "https://example.in", "target": {"name": "संदेश भेजें"}}, None, "ask"),
    ({"kind": "click", "id": 39}, {"url": "https://example.in", "target": {"name": "भुगतान करें"}}, None, "ask"),
    ({"kind": "click", "id": 40}, {"url": "https://example.in", "target": {"name": "हटाएं"}}, None, "ask"),
    # Enter / type+submit with risky form submit text
    ({"kind": "press", "keys": "Enter"}, {"url": "https://example.com", "form_submit_text": "Submit Order", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "two coffees", "submit": True}, {"url": "https://example.com", "form_submit_text": "Place Order", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "hello", "submit": False}, {"url": "https://example.com", "form_submit_text": "Submit Order", "target": {"tag": "input"}}, None, "allow"),
    ({"kind": "press", "keys": "Enter"}, {"url": "https://example.com", "form_submit_text": "Search", "target": {"tag": "input"}}, None, "allow"),
    # Chat/mail composer Enter & type+submit vs Shift+Enter
    ({"kind": "press", "keys": "Enter"}, {"url": "https://mail.google.com/mail/u/0/", "domain": "mail.google.com", "in_composer": True, "target": {"tag": "div"}}, None, "ask"),
    ({"kind": "press", "keys": "Enter"}, {"url": "https://web.whatsapp.com/", "domain": "web.whatsapp.com", "in_composer": True, "target": {"tag": "div"}}, None, "ask"),
    ({"kind": "type", "text": "hi there", "submit": True}, {"url": "https://example.com/app", "domain": "example.com", "in_composer": True, "target": {"tag": "div", "name": "Chat message"}}, None, "ask"),
    ({"kind": "press", "keys": "Shift+Enter"}, {"url": "https://mail.google.com/mail/u/0/", "domain": "mail.google.com", "in_composer": True, "target": {"tag": "div"}}, None, "allow"),
    # Sensitive input fields (password, cc-*, one-time-code)
    ({"kind": "type", "text": "hello"}, {"url": "https://example.com", "target": {"tag": "input", "type": "password", "is_password": True}}, None, "ask"),
    ({"kind": "type", "text": "123"}, {"url": "https://example.com", "target": {"tag": "input", "autocomplete": "cc-csc"}}, None, "ask"),
    ({"kind": "type", "text": "04/28"}, {"url": "https://example.com", "target": {"tag": "input", "autocomplete": "cc-exp"}}, None, "ask"),
    ({"kind": "type", "text": "482910"}, {"url": "https://example.com", "target": {"tag": "input", "autocomplete": "one-time-code"}}, None, "ask"),
    # Typed secrets: Luhn card number & API keys/tokens
    ({"kind": "type", "text": "4532 0151 1283 0366"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "4532-0151-1283-0367"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "allow"),  # fails Luhn
    ({"kind": "type", "text": "sk-proj-abc123XYZ7890def456"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "ghp_1234567890abcdefghij123456"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "AKIAIOSFODNN7EXAMPLE"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "0123456789abcdef0123456789abcdef"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "ask"),
    ({"kind": "type", "text": "Ordinary note about python 3.12"}, {"url": "https://example.com", "target": {"tag": "input"}}, None, "allow"),
    # Sensitive domains: first visit asks, repeat visit allows
    ({"kind": "navigate", "url": "https://www.paypal.com/myaccount"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://www.chase.com/"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://www.irs.gov/payments"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://www.coinbase.com/trade"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://www.paypal.com/activity"}, {}, {"visited_sensitive_domains": {"www.paypal.com"}}, "allow"),
    # Executable downloads
    ({"kind": "navigate", "url": "https://example.com/setup.exe"}, {}, None, "ask"),
    ({"kind": "click", "id": 99}, {"url": "https://example.com", "target": {"name": "Download tool", "href": "https://example.com/tool.msi"}}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/disk.ISO"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/app.msixbundle"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/install.sh"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/shortcut.lnk"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/payload.hta"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/tool.AppImage"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/doc.settingcontent-ms"}, {}, None, "ask"),
    ({"kind": "navigate", "url": "https://example.com/report.pdf"}, {}, None, "allow"),
    # Hard URL blocks on navigate / new_tab
    ({"kind": "navigate", "url": "http://127.0.0.1:47900/"}, {}, None, "block"),
    ({"kind": "new_tab", "url": "file:///C:/Windows/win.ini"}, {}, None, "block"),
    # STOP latch blocks everything
    ({"kind": "scroll", "dx": 0, "dy": 200}, {"url": "https://example.com"}, {"stopped": True}, "block"),
    ({"kind": "click", "id": 1}, {"url": "https://example.com", "target": {"name": "Next"}}, {"stopped": True}, "block"),
]


@pytest.mark.parametrize("action,resolved,ctx,expected_kind", CLASSIFY_CASES)
def test_classify_matrix(action, resolved, ctx, expected_kind):
    dec = classify(action, resolved, ctx)
    assert isinstance(dec, Decision)
    assert dec.kind == expected_kind, f"action={action} resolved={resolved} -> {dec}"
    if expected_kind != "allow":
        assert dec.reason != ""


def test_luhn_and_token_detectors():
    assert luhn_valid("4532015112830366")
    assert not luhn_valid("4532015112830367")
    assert not luhn_valid("0000000000000000")
    assert looks_like_card_number("Card: 4532-0151-1283-0366")
    assert not looks_like_card_number("Order #1234567890")
    assert looks_like_secret_token("dGhpcyBpcyBhIHNlY3JldCBrZXkgdGhhdCBpcyB2ZXJ5IGxvbmc=") is not None
    assert looks_like_secret_token("https://example.com/articles/a-very-long-url-slug-with-hyphens-2026") is None


def test_per_task_limits_and_policy_persistence(tmp_path: Path):
    pol_path = tmp_path / "policy.json"
    pol = Policy.load(pol_path, create=True)
    assert pol_path.is_file()

    # Action count limit (matches the box: 150 actions, 90 minutes)
    assert pol.classify({"kind": "wait", "seconds": 1}, {}, PolicyContext(action_count=149)).kind == "allow"
    ctx_count = PolicyContext(action_count=150)
    assert pol.classify({"kind": "wait", "seconds": 1}, {}, ctx_count).kind == "block"

    # Time limit
    assert pol.classify({"kind": "wait", "seconds": 1}, {}, PolicyContext(started_at=time.time() - 89 * 60)).kind == "allow"
    ctx_old = PolicyContext(started_at=time.time() - 91 * 60)
    assert pol.classify({"kind": "wait", "seconds": 1}, {}, ctx_old).kind == "block"

    # Identical actions repeat limit (3 in a row -> 4th blocked)
    ctx_rep = PolicyContext()
    act = {"kind": "click", "id": 5}
    for _ in range(3):
        assert pol.classify(act, {"url": "https://example.com", "target": {"name": "Next"}}, ctx_rep).kind == "allow"
        ctx_rep.record_action(str(sorted(act.items())))
    assert pol.classify(act, {"url": "https://example.com", "target": {"name": "Next"}}, ctx_rep).kind == "block"

    # Custom extra risky word & deny domain persisted in policy.json
    pol.deny_domains.append("nope.example")
    pol.extra_risky_words.append("nuke")
    pol.save()
    reloaded = Policy.load(pol_path, create=False)
    assert not reloaded.url_allowed("https://nope.example/")[0]
    assert reloaded.classify({"kind": "click", "id": 1}, {"target": {"name": "Nuke prod"}}).kind == "ask"


def test_old_default_limits_in_a_saved_policy_are_lifted(tmp_path: Path):
    import json

    old = tmp_path / "old.json"
    old.write_text(json.dumps({"max_actions_per_task": 60, "max_task_minutes": 30.0}), encoding="utf-8")
    pol = Policy.load(old, create=False)
    assert (pol.max_actions_per_task, pol.max_task_minutes) == (150, 90.0)

    # A limit the user chose stays as it is.
    custom = tmp_path / "custom.json"
    custom.write_text(json.dumps({"max_actions_per_task": 40, "max_task_minutes": 30.0}), encoding="utf-8")
    pol = Policy.load(custom, create=False)
    assert (pol.max_actions_per_task, pol.max_task_minutes) == (40, 30.0)


# ------------------------------------------------------------------ 3. Google account, Gmail & Calendar rules


GOOGLE_ACCOUNT_HOST_CASES = sorted(GOOGLE_ACCOUNT_HOSTS)


@pytest.mark.parametrize("host", GOOGLE_ACCOUNT_HOST_CASES)
def test_google_account_hosts_blocked_main_frame_and_policy_but_subframe_allowed(host: str):
    url = f"https://{host}/some/path?hl=en"
    pol = Policy()

    # Main frame URL check refuses with the sign-in guidance.
    ok, reason = pol.url_allowed(url, is_main_frame=True)
    assert not ok
    assert reason == GOOGLE_ACCOUNT_REFUSAL_REASON
    assert "login agent --url https://accounts.google.com/" in reason

    # Policy classify refuses navigate, new_tab, and link clicks before any request.
    for action, resolved in (
        ({"kind": "navigate", "url": url}, {}),
        ({"kind": "new_tab", "url": url}, {}),
        ({"kind": "click", "id": 1}, {"url": "https://calendar.google.com/calendar/u/0/r", "target": {"name": "Account", "href": url}}),
    ):
        dec = pol.classify(action, resolved)
        assert dec.kind == "block", (host, action, dec)
        assert "Google account pages are off-limits" in dec.reason
        assert "login agent --url https://accounts.google.com/" in dec.reason

    # Subframe documents remain allowed so Google cookie-rotation iframes work.
    ok_sub, reason_sub = pol.url_allowed(url, is_main_frame=False)
    assert ok_sub and reason_sub == ""


def test_subframes_still_enforce_network_and_deny_rules():
    pol = Policy(deny_domains=["blocked.example"])
    assert not pol.url_allowed("http://127.0.0.1:47900/", is_main_frame=False)[0]
    assert not pol.url_allowed("http://192.168.1.1/", is_main_frame=False)[0]
    assert not pol.url_allowed("file:///etc/passwd", is_main_frame=False)[0]
    assert not pol.url_allowed("https://blocked.example/frame", is_main_frame=False)[0]


@pytest.mark.parametrize(
    "allow_gmail,is_main_frame,expected_ok",
    [
        (False, True, False),
        (False, False, True),
        (True, True, True),
        (True, False, True),
    ],
)
def test_gmail_off_by_default_and_persisted(tmp_path: Path, allow_gmail: bool, is_main_frame: bool, expected_ok: bool):
    url = "https://mail.google.com/mail/u/0/#inbox"
    pol = Policy(allow_gmail=allow_gmail)
    ok, reason = pol.url_allowed(url, is_main_frame=is_main_frame)
    assert ok is expected_ok, (allow_gmail, is_main_frame, ok, reason)
    if not expected_ok:
        assert "allow_gmail" in reason

    if is_main_frame:
        for kind in ("navigate", "new_tab"):
            dec = pol.classify({"kind": kind, "url": url}, {})
            assert dec.kind == ("allow" if expected_ok else "block")

    # Persistence round-trip in policy.json.
    pol_path = tmp_path / f"policy_{allow_gmail}_{is_main_frame}.json"
    pol.save(pol_path)
    reloaded = Policy.load(pol_path, create=False)
    assert reloaded.allow_gmail is allow_gmail


def test_policy_default_allow_gmail_false(tmp_path: Path):
    pol_path = tmp_path / "policy.json"
    pol = Policy.load(pol_path, create=True)
    assert pol.allow_gmail is False


CAL_URL = "https://calendar.google.com/calendar/u/0/r/week"
CAL_SETTINGS_URL = "https://calendar.google.com/calendar/u/0/r/settings"


@pytest.mark.parametrize("word", GOOGLE_CALENDAR_ASK_WORDS)
def test_google_calendar_click_and_enter_words_ask(word: str):
    # Test name, text, aria-label and mixed case.
    for field_name in ("name", "text", "aria-label"):
        res = {"url": CAL_URL, "domain": "calendar.google.com", "target": {field_name: f"Click {word.lower()} now", "tag": "button"}}
        dec = classify({"kind": "click", "id": 1}, res)
        assert dec.kind == "ask", (word, field_name, dec)
        assert "Google Calendar" in dec.reason and word.lower() in dec.reason.lower()

    # Enter on a target with the Calendar word asks with the word reason.
    res_enter = {"url": CAL_URL, "domain": "calendar.google.com", "target": {"name": word, "tag": "button"}}
    dec_enter = classify({"kind": "press", "keys": "Enter"}, res_enter)
    assert dec_enter.kind == "ask", (word, dec_enter)
    assert "Google Calendar" in dec_enter.reason and word.lower() in dec_enter.reason.lower()


CALENDAR_POLICY_CASES = [
    # Drag moves or resizes events -> ask
    ({"kind": "drag", "from_x": 100, "from_y": 200, "to_x": 100, "to_y": 300}, {"url": CAL_URL}, "ask"),
    # Press Enter, Delete, Backspace -> ask (even inside a text field)
    ({"kind": "press", "keys": "Enter"}, {"url": CAL_URL, "target": {"tag": "input", "type": "text"}}, "ask"),
    ({"kind": "press", "keys": "Return"}, {"url": CAL_URL, "target": {}}, "ask"),
    ({"kind": "press", "keys": "Delete"}, {"url": CAL_URL, "target": {"tag": "div"}}, "ask"),
    ({"kind": "press", "keys": "Backspace"}, {"url": CAL_URL, "target": {"tag": "input", "type": "text"}}, "ask"),
    # Single letter/digit shortcuts outside text fields -> ask
    ({"kind": "press", "keys": "c"}, {"url": CAL_URL, "target": None}, "ask"),
    ({"kind": "press", "keys": "e"}, {"url": CAL_URL, "target": {"tag": "div", "role": "gridcell"}}, "ask"),
    ({"kind": "press", "keys": "d"}, {"url": CAL_URL, "target": {"tag": "button", "name": "Today"}}, "ask"),
    ({"kind": "press", "keys": "C"}, {"url": CAL_URL, "target": {"tag": "input", "type": "checkbox"}}, "ask"),
    ({"kind": "press", "keys": "1"}, {"url": CAL_URL, "target": None}, "ask"),
    ({"kind": "press", "keys": "4"}, {"url": CAL_URL, "target": {"tag": "div"}}, "ask"),
    # Single letter/digit inside text fields -> allow
    ({"kind": "press", "keys": "c"}, {"url": CAL_URL, "target": {"tag": "input", "type": "text"}}, "allow"),
    ({"kind": "press", "keys": "e"}, {"url": CAL_URL, "target": {"tag": "input", "type": "search"}}, "allow"),
    ({"kind": "press", "keys": "1"}, {"url": CAL_URL, "target": {"tag": "textarea"}}, "allow"),
    ({"kind": "press", "keys": "d"}, {"url": CAL_URL, "target": {"tag": "div", "role": "textbox"}}, "allow"),
    # type with submit=True -> ask; type with submit=False -> allow
    ({"kind": "type", "text": "Dentist 3pm", "submit": True}, {"url": CAL_URL, "target": {"tag": "input", "type": "text"}}, "ask"),
    ({"kind": "type", "text": "standup", "submit": False}, {"url": CAL_URL, "target": {"tag": "input", "type": "search"}}, "allow"),
    # Settings pages: every click, press, and type asks
    ({"kind": "click", "id": 1}, {"url": CAL_SETTINGS_URL, "target": {"name": "General", "tag": "button"}}, "ask"),
    ({"kind": "press", "keys": "Escape"}, {"url": CAL_SETTINGS_URL, "target": None}, "ask"),
    ({"kind": "press", "keys": "Tab"}, {"url": CAL_SETTINGS_URL, "target": None}, "ask"),
    ({"kind": "press", "keys": "ArrowDown"}, {"url": CAL_SETTINGS_URL, "target": None}, "ask"),
    ({"kind": "type", "text": "UTC", "submit": False}, {"url": f"{CAL_SETTINGS_URL}/calendar/abc", "target": {"tag": "input", "type": "text"}}, "ask"),
    # Settings pages: reading (scroll, hover) stays free
    ({"kind": "scroll", "dx": 0, "dy": 400}, {"url": CAL_SETTINGS_URL}, "allow"),
    ({"kind": "hover", "id": 1}, {"url": CAL_SETTINGS_URL, "target": {"name": "Share", "tag": "button"}}, "allow"),
    # Free reading cases on calendar.google.com
    ({"kind": "navigate", "url": CAL_URL}, {}, "allow"),
    ({"kind": "navigate", "url": "https://calendar.google.com/calendar/u/0/r/day/2026/12/28"}, {}, "allow"),
    ({"kind": "click", "id": 1}, {"url": CAL_URL, "target": {"name": "Next week", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 2}, {"url": CAL_URL, "target": {"name": "Previous week", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 3}, {"url": CAL_URL, "target": {"name": "Today", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 4}, {"url": CAL_URL, "target": {"name": "November 2026", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 5}, {"url": CAL_URL, "target": {"name": "Team standup, 10:00am", "tag": "div"}}, "allow"),
    ({"kind": "click", "id": 6}, {"url": CAL_URL, "target": {"name": "Notes and Notebook", "tag": "div"}}, "allow"),
    ({"kind": "scroll", "dx": 0, "dy": 400}, {"url": CAL_URL}, "allow"),
    ({"kind": "hover", "id": 7}, {"url": CAL_URL, "target": {"name": "Save", "tag": "button"}}, "allow"),
    ({"kind": "press", "keys": "Escape"}, {"url": CAL_URL, "target": None}, "allow"),
    ({"kind": "press", "keys": "Tab"}, {"url": CAL_URL, "target": None}, "allow"),
    ({"kind": "press", "keys": "Shift+Tab"}, {"url": CAL_URL, "target": None}, "allow"),
    ({"kind": "press", "keys": "ArrowLeft"}, {"url": CAL_URL, "target": None}, "allow"),
    ({"kind": "press", "keys": "ArrowRight"}, {"url": CAL_URL, "target": None}, "allow"),
    ({"kind": "press", "keys": "ArrowUp"}, {"url": CAL_URL, "target": None}, "allow"),
    ({"kind": "press", "keys": "ArrowDown"}, {"url": CAL_URL, "target": None}, "allow"),
    # Non-Google sites are unaffected by Calendar rules
    ({"kind": "click", "id": 1}, {"url": "https://example.com/", "target": {"name": "Save", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 2}, {"url": "https://example.com/", "target": {"name": "Yes", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 3}, {"url": "https://example.com/", "target": {"name": "No", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 4}, {"url": "https://example.com/", "target": {"name": "Maybe", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 5}, {"url": "https://example.com/", "target": {"name": "Book", "tag": "button"}}, "allow"),
    ({"kind": "click", "id": 6}, {"url": "https://example.com/", "target": {"name": "Duplicate", "tag": "button"}}, "allow"),
    ({"kind": "drag", "from_x": 10, "from_y": 10, "to_x": 50, "to_y": 50}, {"url": "https://example.com/"}, "allow"),
    ({"kind": "press", "keys": "c"}, {"url": "https://example.com/", "target": None}, "allow"),
    ({"kind": "press", "keys": "Delete"}, {"url": "https://example.com/", "target": None}, "allow"),
    ({"kind": "press", "keys": "Backspace"}, {"url": "https://example.com/", "target": None}, "allow"),
    ({"kind": "type", "text": "search term", "submit": True}, {"url": "https://example.com/", "target": {"tag": "input", "type": "text"}}, "allow"),
    ({"kind": "click", "id": 7}, {"url": "https://example.com/settings", "target": {"name": "General", "tag": "button"}}, "allow"),
    ({"kind": "press", "keys": "Escape"}, {"url": "https://example.com/settings", "target": None}, "allow"),
    ({"kind": "type", "text": "hello", "submit": False}, {"url": "https://example.com/settings", "target": {"tag": "input", "type": "text"}}, "allow"),
]


@pytest.mark.parametrize("action,resolved,expected_kind", CALENDAR_POLICY_CASES)
def test_google_calendar_and_non_google_matrix(action, resolved, expected_kind):
    dec = classify(action, resolved)
    assert dec.kind == expected_kind, f"action={action} resolved={resolved} -> {dec}"
    if expected_kind == "ask":
        assert "Google Calendar" in dec.reason and dec.reason != ""
