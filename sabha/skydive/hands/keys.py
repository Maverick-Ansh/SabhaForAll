"""Translate key combo strings into CDP `Input.dispatchKeyEvent` parameter dictionaries.

Supports combos like "Enter", "Control+A", "Shift+Tab", "Control+Shift+Enter", "ArrowDown",
"PageDown", "F5", "Meta+K", and single printable characters. Rejects unknown keys with
`ValueError`. Per docs/SKYDIVE.md section 4, `Control` maps to `Meta` on macOS only for the
shortcuts A, C, V, X, Z.
"""

from __future__ import annotations

import sys
from typing import Any

# CDP Input.dispatchKeyEvent modifier bitmask
MOD_ALT = 1
MOD_CTRL = 2
MOD_META = 4
MOD_SHIFT = 8

_MAC_CTRL_TO_META_KEYS = frozenset({"a", "c", "v", "x", "z"})

# Modifier canonical name -> (bitmask, key, code, vk)
_MODIFIERS: dict[str, tuple[int, str, str, int]] = {
    "alt": (MOD_ALT, "Alt", "AltLeft", 18),
    "option": (MOD_ALT, "Alt", "AltLeft", 18),
    "control": (MOD_CTRL, "Control", "ControlLeft", 17),
    "ctrl": (MOD_CTRL, "Control", "ControlLeft", 17),
    "meta": (MOD_META, "Meta", "MetaLeft", 91),
    "cmd": (MOD_META, "Meta", "MetaLeft", 91),
    "command": (MOD_META, "Meta", "MetaLeft", 91),
    "shift": (MOD_SHIFT, "Shift", "ShiftLeft", 16),
}

# Named non-character keys (lowercase lookup -> (key, code, vk, text))
_NAMED_KEYS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "del": ("Delete", "Delete", 46, ""),
    "insert": ("Insert", "Insert", 45, ""),
    "space": (" ", "Space", 32, " "),
    "spacebar": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "capslock": ("CapsLock", "CapsLock", 20, ""),
    "numlock": ("NumLock", "NumLock", 144, ""),
    "scrolllock": ("ScrollLock", "ScrollLock", 145, ""),
    "printscreen": ("PrintScreen", "PrintScreen", 44, ""),
    "pause": ("Pause", "Pause", 19, ""),
    "contextmenu": ("ContextMenu", "ContextMenu", 93, ""),
}

for _fn in range(1, 25):
    _NAMED_KEYS[f"f{_fn}"] = (f"F{_fn}", f"F{_fn}", 111 + _fn, "")

# US QWERTY punctuation mapping: char -> (code, vk, shifted, unmodified_char)
_PUNCTUATION: dict[str, tuple[str, int, bool, str]] = {
    "`": ("Backquote", 192, False, "`"),
    "~": ("Backquote", 192, True, "`"),
    "-": ("Minus", 189, False, "-"),
    "_": ("Minus", 189, True, "-"),
    "=": ("Equal", 187, False, "="),
    "+": ("Equal", 187, True, "="),
    "[": ("BracketLeft", 219, False, "["),
    "{": ("BracketLeft", 219, True, "["),
    "]": ("BracketRight", 221, False, "]"),
    "}": ("BracketRight", 221, True, "]"),
    "\\": ("Backslash", 220, False, "\\"),
    "|": ("Backslash", 220, True, "\\"),
    ";": ("Semicolon", 186, False, ";"),
    ":": ("Semicolon", 186, True, ";"),
    "'": ("Quote", 222, False, "'"),
    '"': ("Quote", 222, True, "'"),
    ",": ("Comma", 188, False, ","),
    "<": ("Comma", 188, True, ","),
    ".": ("Period", 190, False, "."),
    ">": ("Period", 190, True, "."),
    "/": ("Slash", 191, False, "/"),
    "?": ("Slash", 191, True, "/"),
    "!": ("Digit1", 49, True, "1"),
    "@": ("Digit2", 50, True, "2"),
    "#": ("Digit3", 51, True, "3"),
    "$": ("Digit4", 52, True, "4"),
    "%": ("Digit5", 53, True, "5"),
    "^": ("Digit6", 54, True, "6"),
    "&": ("Digit7", 55, True, "7"),
    "*": ("Digit8", 56, True, "8"),
    "(": ("Digit9", 57, True, "9"),
    ")": ("Digit0", 48, True, "0"),
}


def _split_combo(combo: str) -> list[str]:
    """Split a key combo string on `+`, preserving a literal `+` key (e.g. '+' or 'Control++')."""
    if not isinstance(combo, str) or not combo:
        raise ValueError("key combo must be a non-empty string")
    if combo == "+":
        return ["+"]
    # Allow "Control++" -> ["Control", "+"], but reject trailing "+" like "Control+".
    if combo.endswith("++"):
        prefix = combo[:-2]
        if not prefix or prefix.endswith("+"):
            raise ValueError(f"malformed key combo: {combo!r}")
        parts = prefix.split("+") + ["+"]
    else:
        parts = combo.split("+")
    if any(p == "" for p in parts):
        raise ValueError(f"malformed key combo: {combo!r}")
    return parts


def _resolve_main_key(token: str) -> tuple[str, str, int, str, str, bool]:
    """Resolve a non-modifier key token to `(key, code, vk, text, unmodified_text, implies_shift)`."""
    low = token.lower()
    if low in _NAMED_KEYS:
        key, code, vk, text = _NAMED_KEYS[low]
        return key, code, vk, text, text, False

    if len(token) == 1:
        ch = token
        if ch == " ":
            return " ", "Space", 32, " ", " ", False
        if "a" <= ch <= "z":
            vk = ord(ch.upper())
            return ch, f"Key{ch.upper()}", vk, ch, ch, False
        if "A" <= ch <= "Z":
            vk = ord(ch)
            return ch, f"Key{ch}", vk, ch, ch.lower(), True
        if "0" <= ch <= "9":
            vk = ord(ch)
            return ch, f"Digit{ch}", vk, ch, ch, False
        if ch in _PUNCTUATION:
            code, vk, shifted, unmod = _PUNCTUATION[ch]
            return ch, code, vk, ch, unmod, shifted
        if ch.isprintable():
            return ch, "", 0, ch, ch, False

    raise ValueError(f"unknown key: {token!r}")


def key_events(combo: str, *, platform: str | None = None) -> list[dict[str, Any]]:
    """Translate a key combo string into a list of CDP `Input.dispatchKeyEvent` param dicts.

    Example:
        key_events("Control+A") -> [rawKeyDown(Control), rawKeyDown(a, mod=2), keyUp(a), keyUp(Control)]
        key_events("Enter")     -> [rawKeyDown(Enter), char(\\r), keyUp(Enter)]
    """
    parts = _split_combo(combo)
    plat = sys.platform if platform is None else platform

    # Single standalone modifier key (e.g. "Shift", "Control").
    if len(parts) == 1 and parts[0].lower() in _MODIFIERS:
        bit, key, code, vk = _MODIFIERS[parts[0].lower()]
        base = {
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
        }
        return [
            {"type": "rawKeyDown", "modifiers": bit, **base},
            {"type": "keyUp", "modifiers": 0, **base},
        ]

    mod_tokens = parts[:-1]
    main_token = parts[-1]

    # Parse modifiers.
    mods: list[tuple[int, str, str, int]] = []
    seen_bits: set[int] = set()
    for mt in mod_tokens:
        spec = _MODIFIERS.get(mt.lower())
        if spec is None:
            raise ValueError(f"unknown modifier key: {mt!r} in {combo!r}")
        if spec[0] not in seen_bits:
            seen_bits.add(spec[0])
            mods.append(spec)

    # Reject a modifier in the main key slot when combined with other modifiers (e.g. "Control+Shift").
    if main_token.lower() in _MODIFIERS:
        raise ValueError(f"missing non-modifier key in combo: {combo!r}")

    key, code, vk, text, unmod_text, implies_shift = _resolve_main_key(main_token)

    # macOS shortcut mapping: Control -> Meta only for A, C, V, X, Z (SKYDIVE.md section 4).
    if plat == "darwin" and (MOD_CTRL in seen_bits) and (MOD_META not in seen_bits):
        if key.lower() in _MAC_CTRL_TO_META_KEYS:
            mods = [_MODIFIERS["meta"] if m[0] == MOD_CTRL else m for m in mods]
            seen_bits.discard(MOD_CTRL)
            seen_bits.add(MOD_META)

    # For "Control+A" (uppercase letter with Ctrl/Alt/Meta but without explicit Shift),
    # do NOT implicitly add Shift — "Control+A" means Ctrl+a, whereas "Control+Shift+A" has Shift.
    has_command_mod = bool(seen_bits & {MOD_CTRL, MOD_ALT, MOD_META})
    if has_command_mod and len(main_token) == 1 and "A" <= main_token <= "Z" and MOD_SHIFT not in seen_bits:
        key = main_token.lower()
        text = key
        implies_shift = False
    elif implies_shift and MOD_SHIFT not in seen_bits:
        seen_bits.add(MOD_SHIFT)
        mods.append(_MODIFIERS["shift"])
    elif MOD_SHIFT in seen_bits and len(main_token) == 1 and "a" <= main_token <= "z":
        key = main_token.upper()
        text = key

    events: list[dict[str, Any]] = []
    active_mask = 0

    # 1. Press modifiers in order.
    for bit, m_key, m_code, m_vk in mods:
        active_mask |= bit
        events.append(
            {
                "type": "rawKeyDown",
                "modifiers": active_mask,
                "key": m_key,
                "code": m_code,
                "windowsVirtualKeyCode": m_vk,
                "nativeVirtualKeyCode": m_vk,
            }
        )

    # 2. Press main key.
    main_base: dict[str, Any] = {
        "modifiers": active_mask,
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
    }
    send_char = bool(text) and not has_command_mod
    if send_char:
        events.append({"type": "rawKeyDown", **main_base, "text": text, "unmodifiedText": unmod_text})
        events.append({"type": "char", **main_base, "text": text, "unmodifiedText": unmod_text})
    else:
        events.append({"type": "rawKeyDown", **main_base})

    # 3. Release main key.
    events.append({"type": "keyUp", **main_base})

    # 4. Release modifiers in reverse order.
    for bit, m_key, m_code, m_vk in reversed(mods):
        active_mask &= ~bit
        events.append(
            {
                "type": "keyUp",
                "modifiers": active_mask,
                "key": m_key,
                "code": m_code,
                "windowsVirtualKeyCode": m_vk,
                "nativeVirtualKeyCode": m_vk,
            }
        )

    return events
