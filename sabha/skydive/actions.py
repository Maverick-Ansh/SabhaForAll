"""The model's tools and how a tool call becomes an action for the hands (docs/SKYDIVE.md section 4).

The model points in [0, 1000] of the screenshot it was shown (Holo's convention). Hands work in CSS pixels
of the agent tab's viewport, which is the same space as the screenshot. Conversion happens here, once,
against the size of the screenshot the model actually saw.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

COORD_MAX = 1000
MAX_TEXT = 4000  # characters one `type` call may enter
SCROLL_MIN, SCROLL_MAX, SCROLL_DEFAULT = 0.25, 2.0, 0.8  # in screens; big jumps made the model lose its place
WAIT_MIN, WAIT_MAX = 0.2, 10.0  # seconds
_KEY_PART = re.compile(r"^(?:[A-Za-z]+[0-9]*|[0-9]|F[0-9]{1,2}|.)$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:[0-9]{1,5})?$", re.I)


def _point(desc: str) -> dict:
    return {
        "element": {"type": "string", "description": f"What you are {desc}, in a few words (e.g. 'Run all button')."},
        "x": {"type": "integer", "minimum": 0, "maximum": COORD_MAX, "description": "Horizontal position, 0-1000 of the screenshot."},
        "y": {"type": "integer", "minimum": 0, "maximum": COORD_MAX, "description": "Vertical position, 0-1000 of the screenshot."},
        "id": {"type": "integer", "description": "The element's number from the element list, when it is listed. Preferred."},
    }


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False}}}


TOOLS: list[dict] = [
    _tool("click", "Click at a point of the screenshot (or on a listed element).",
          {**_point("clicking"),
           "button": {"type": "string", "enum": ["left", "right", "middle"]},
           "clicks": {"type": "integer", "enum": [1, 2], "description": "2 for a double click."}},
          ["element", "x", "y"]),
    _tool("type", "Type text. Clicks the given field first when a position or id is given.",
          {"text": {"type": "string"}, **_point("typing into"),
           "clear": {"type": "boolean", "description": "Remove the field's current text first."},
           "submit": {"type": "boolean", "description": "Press Enter after typing."}},
          ["text"]),
    _tool("press", "Press a key or a shortcut, e.g. 'Enter', 'Escape', 'Control+A', 'Shift+Tab', 'Control+Enter'.",
          {"keys": {"type": "string"}}, ["keys"]),
    _tool("scroll", "Scroll the page, or the part of it under the given point.",
          {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
           "amount": {"type": "number", "minimum": SCROLL_MIN, "maximum": SCROLL_MAX,
                      "description": "How far, in screens (default 0.8)."},
           "x": {"type": "integer", "minimum": 0, "maximum": COORD_MAX},
           "y": {"type": "integer", "minimum": 0, "maximum": COORD_MAX}},
          ["direction"]),
    _tool("hover", "Move the pointer over something without clicking (to open a menu or a tooltip).",
          _point("hovering over"), ["element", "x", "y"]),
    _tool("drag", "Drag from one point to another (sliders, reordering, drawing).",
          {"from_x": {"type": "integer", "minimum": 0, "maximum": COORD_MAX},
           "from_y": {"type": "integer", "minimum": 0, "maximum": COORD_MAX},
           "to_x": {"type": "integer", "minimum": 0, "maximum": COORD_MAX},
           "to_y": {"type": "integer", "minimum": 0, "maximum": COORD_MAX}},
          ["from_x", "from_y", "to_x", "to_y"]),
    _tool("select_option", "Choose an option of a drop-down list (a <select> element) by its visible text.",
          {**_point("choosing in"), "option": {"type": "string"}}, ["element", "x", "y", "option"]),
    _tool("navigate", "Open a web address in the current tab.", {"url": {"type": "string"}}, ["url"]),
    _tool("back", "Go back one page in the current tab.", {}, []),
    _tool("forward", "Go forward one page in the current tab.", {}, []),
    _tool("reload", "Reload the current tab.", {}, []),
    _tool("new_tab", "Open a web address in a new tab of the agent's browser.", {"url": {"type": "string"}}, ["url"]),
    _tool("switch_tab", "Switch to another of the agent's tabs, by its id from the tab list.", {"tab": {"type": "string"}}, ["tab"]),
    _tool("close_tab", "Close one of the agent's tabs, by its id from the tab list.", {"tab": {"type": "string"}}, ["tab"]),
    _tool("dialog", "Answer the open browser dialog (alert, confirm, prompt, leave-page).",
          {"accept": {"type": "boolean"}, "text": {"type": "string", "description": "Text for a prompt dialog."}}, ["accept"]),
    _tool("wait", "Wait for the page, optionally until some text appears.",
          {"seconds": {"type": "number", "minimum": WAIT_MIN, "maximum": WAIT_MAX},
           "until_text": {"type": "string"}}, ["seconds"]),
    _tool("ask_user", "Ask the user a question and wait for the answer (missing details, a login, a choice only they can make).",
          {"question": {"type": "string"}}, ["question"]),
    _tool("answer", "Finish the task: report the result to the user. Only after the screen shows the task is done.",
          {"content": {"type": "string"}}, ["content"]),
]

TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOLS)


@dataclass
class Shot:
    """Size of the screenshot the model was shown, and the elements listed with it."""
    w: int
    h: int
    element_ids: frozenset[int] = field(default_factory=frozenset)
    tab_ids: frozenset[str] = field(default_factory=frozenset)


@dataclass
class Parsed:
    kind: str  # "act" | "ask" | "answer" | "error"
    action: dict | None = None
    text: str = ""


class ToolError(ValueError):
    pass


def _int(args: dict, name: str, lo: int, hi: int, required: bool = True) -> int | None:
    v = args.get(name)
    if v is None:
        if required:
            raise ToolError(f"'{name}' is required")
        return None
    if isinstance(v, bool):
        raise ToolError(f"'{name}' must be a number")
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, str) and re.fullmatch(r"-?\d+(\.0+)?", v.strip()):
        v = int(float(v))
    if not isinstance(v, int):
        raise ToolError(f"'{name}' must be a whole number")
    if not lo <= v <= hi:
        raise ToolError(f"'{name}' must be between {lo} and {hi}")
    return v


def _num(args: dict, name: str, lo: float, hi: float, default: float | None = None) -> float:
    v = args.get(name, default)
    if v is None:
        raise ToolError(f"'{name}' is required")
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ToolError(f"'{name}' must be a number")
    try:
        f = float(v)
    except ValueError:
        raise ToolError(f"'{name}' must be a number") from None
    if f != f or not lo <= f <= hi:
        raise ToolError(f"'{name}' must be between {lo} and {hi}")
    return f


def _str(args: dict, name: str, required: bool = True, max_len: int = 500) -> str:
    v = args.get(name)
    if v is None or (isinstance(v, str) and not v.strip() and required):
        if required:
            raise ToolError(f"'{name}' is required")
        return ""
    if not isinstance(v, str):
        raise ToolError(f"'{name}' must be text")
    if len(v) > max_len:
        raise ToolError(f"'{name}' is longer than {max_len} characters")
    return v


def _bool(args: dict, name: str, default: bool = False) -> bool:
    v = args.get(name, default)
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false"):
        return v.lower() == "true"
    if v is None:
        return default
    raise ToolError(f"'{name}' must be true or false")


def to_css(v: int, size: int) -> int:
    """A [0, 1000] coordinate of an image `size` pixels long, as a pixel inside it."""
    return max(0, min(size - 1, round(v / COORD_MAX * size)))


def to_norm(px: float, size: int) -> int:
    """A CSS pixel position as the model's [0, 1000] scale (used to list elements in the model's terms)."""
    if size <= 0:
        return 0
    return max(0, min(COORD_MAX, round(px / size * COORD_MAX)))


def normalize_url(raw: str) -> str:
    """http(s) URLs only. A bare host like 'kaggle.com/code' gets https://."""
    u = raw.strip()
    if not u:
        raise ToolError("'url' is empty")
    if u == "about:blank":
        return u
    parts = urlsplit(u)
    if not parts.scheme:
        host = u.split("/", 1)[0]
        if not _HOST.match(host) and host.split(":")[0] != "localhost":
            raise ToolError("'url' must be a web address such as https://www.kaggle.com")
        u = "https://" + u
        parts = urlsplit(u)
    if parts.scheme.lower() not in ("http", "https"):
        raise ToolError(f"only http and https addresses can be opened, not '{parts.scheme}:'")
    if not parts.netloc:
        raise ToolError("'url' has no host")
    return u


def _target(args: dict, shot: Shot, required: bool) -> dict:
    """The point (and element id) an action is aimed at, converted to CSS pixels."""
    out: dict = {}
    el = args.get("id")
    if el is not None:
        el = _int(args, "id", 0, 10**6)
        if el not in shot.element_ids:
            raise ToolError(f"element {el} is not in the latest element list; use x and y, or look again")
        out["id"] = el
    has_xy = args.get("x") is not None or args.get("y") is not None
    if has_xy or (required and "id" not in out):
        x = _int(args, "x", 0, COORD_MAX)
        y = _int(args, "y", 0, COORD_MAX)
        out["x"], out["y"] = to_css(x, shot.w), to_css(y, shot.h)
    if args.get("element") is not None:
        out["element"] = _str(args, "element", required=False, max_len=200)
    return out


def parse_call(name: str, arguments: str | dict | None, shot: Shot | None) -> Parsed:
    """One tool call from the model -> Parsed. Never raises: an invalid call becomes kind "error", whose
    text goes back to the model as the tool result so it can correct itself."""
    try:
        if name not in TOOL_NAMES:
            raise ToolError(f"there is no tool named '{name}'")
        if isinstance(arguments, dict):
            args = arguments
        else:
            try:
                args = json.loads(arguments or "{}")
            except ValueError as e:
                raise ToolError(f"arguments are not valid JSON ({e})") from None
        if not isinstance(args, dict):
            raise ToolError("arguments must be a JSON object")
        if name == "answer":
            return Parsed("answer", text=_str(args, "content", max_len=8000))
        if name == "ask_user":
            return Parsed("ask", text=_str(args, "question", max_len=2000))
        needs_shot = name in ("click", "hover", "select_option", "drag", "type", "scroll")
        if needs_shot and shot is None:
            if name not in ("type", "scroll") or any(args.get(k) is not None for k in ("x", "y", "id")):
                raise ToolError("there is no screenshot to point at yet; look first")
        return Parsed("act", action=_action(name, args, shot or Shot(1, 1)))
    except ToolError as e:
        return Parsed("error", text=f"{name}: {e}")


def _action(name: str, args: dict, shot: Shot) -> dict:
    if name == "click":
        a = {"kind": "click", **_target(args, shot, required=True)}
        a["button"] = args.get("button") or "left"
        if a["button"] not in ("left", "right", "middle"):
            raise ToolError("'button' must be left, right or middle")
        a["clicks"] = _int(args, "clicks", 1, 2, required=False) or 1
        return a
    if name == "hover":
        return {"kind": "hover", **_target(args, shot, required=True)}
    if name == "select_option":
        return {"kind": "select", **_target(args, shot, required=True), "option": _str(args, "option", max_len=300)}
    if name == "type":
        text = args.get("text")
        if not isinstance(text, str) or text == "":
            raise ToolError("'text' is required")
        if len(text) > MAX_TEXT:
            raise ToolError(f"'text' is longer than {MAX_TEXT} characters; type it in parts")
        a = {"kind": "type", "text": text, **_target(args, shot, required=False)}
        a["clear"] = _bool(args, "clear")
        a["submit"] = _bool(args, "submit")
        return a
    if name == "press":
        keys = _str(args, "keys", max_len=60).strip()
        parts = keys.split("+") if keys != "+" else ["+"]
        if not parts or any(not p or not _KEY_PART.match(p) for p in parts):
            raise ToolError(f"'{keys}' is not a key or shortcut like 'Enter' or 'Control+A'")
        return {"kind": "press", "keys": keys}
    if name == "scroll":
        direction = args.get("direction")
        if direction not in ("up", "down", "left", "right"):
            raise ToolError("'direction' must be up, down, left or right")
        # The schema says at most SCROLL_MAX screens; a bigger ask is cut down to it rather than refused (a refusal
        # costs a whole step).
        amount = min(_num(args, "amount", SCROLL_MIN, 50.0, default=SCROLL_DEFAULT), SCROLL_MAX)
        span = shot.h if direction in ("up", "down") else shot.w
        d = round(amount * span) * (-1 if direction in ("up", "left") else 1)
        a = {"kind": "scroll", "dx": d if direction in ("left", "right") else 0, "dy": d if direction in ("up", "down") else 0}
        if args.get("x") is not None or args.get("y") is not None:
            a["x"] = to_css(_int(args, "x", 0, COORD_MAX), shot.w)
            a["y"] = to_css(_int(args, "y", 0, COORD_MAX), shot.h)
        else:
            a["x"], a["y"] = shot.w // 2, shot.h // 2
        return a
    if name == "drag":
        return {"kind": "drag",
                "from_x": to_css(_int(args, "from_x", 0, COORD_MAX), shot.w),
                "from_y": to_css(_int(args, "from_y", 0, COORD_MAX), shot.h),
                "to_x": to_css(_int(args, "to_x", 0, COORD_MAX), shot.w),
                "to_y": to_css(_int(args, "to_y", 0, COORD_MAX), shot.h)}
    if name in ("navigate", "new_tab"):
        return {"kind": name, "url": normalize_url(_str(args, "url", max_len=4000))}
    if name in ("back", "forward", "reload"):
        return {"kind": name}
    if name in ("switch_tab", "close_tab"):
        tab = _str(args, "tab", max_len=20).strip()
        if shot.tab_ids and tab not in shot.tab_ids:
            raise ToolError(f"there is no tab '{tab}'; the tabs are {', '.join(sorted(shot.tab_ids))}")
        return {"kind": name, "tab": tab}
    if name == "dialog":
        a = {"kind": "dialog", "accept": _bool(args, "accept")}
        if args.get("text") is not None:
            a["text"] = _str(args, "text", required=False, max_len=2000)
        return a
    if name == "wait":
        a = {"kind": "wait", "seconds": _num(args, "seconds", WAIT_MIN, WAIT_MAX)}
        if args.get("until_text"):
            a["until_text"] = _str(args, "until_text", max_len=200)
        return a
    raise ToolError(f"there is no tool named '{name}'")  # pragma: no cover - TOOL_NAMES guards this
