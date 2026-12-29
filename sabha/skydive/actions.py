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


# ---- Line format (docs/SKYDIVE.md 4.1): one command per line, parsed as the model streams it ----------------

LINE_VERBS = {
    "click": "click", "type": "type", "press": "press", "scroll": "scroll", "hover": "hover", "drag": "drag",
    "select": "select_option", "select_option": "select_option", "navigate": "navigate", "goto": "navigate",
    "new_tab": "new_tab", "back": "back", "forward": "forward", "reload": "reload", "switch_tab": "switch_tab",
    "close_tab": "close_tab", "dialog": "dialog", "wait": "wait", "ask": "ask_user", "ask_user": "ask_user",
    "answer": "answer",
}
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|\S+')
_LEAD = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+")
_ID = re.compile(r"^#(\d{1,6})$")
_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")


def _unquote(tok: str) -> str:
    try:
        return json.loads(tok)
    except ValueError:
        return tok[1:-1]


def _open_quote(text: str) -> bool:
    """True when `text` has a JSON string that was opened and not closed (a quoted answer running over lines)."""
    in_str = esc = False
    for ch in text:
        if esc:
            esc = False
        elif ch == "\\" and in_str:
            esc = True
        elif ch == '"':
            in_str = not in_str
    return in_str


def line_to_call(line: str, elements: dict[int, tuple[str, int, int]] | None = None) -> tuple[str, dict] | None:
    """One command line -> (tool name, arguments), or None if the line has no command word (prose).

    `elements` maps an element id of the latest observation to (label, x, y), its centre in 0-1000: `click #12`
    then carries the same element, x and y as the tool call would. Raises ToolError for a command word with
    arguments that do not fit, so the model is told what was wrong.
    """
    text = _LEAD.sub("", line.strip(), count=1)
    toks = _TOKEN.findall(text)
    if not toks:
        return None
    verb = toks[0].lower().rstrip(":")
    name = LINE_VERBS.get(verb)
    if name is None:
        return None
    rest = toks[1:]
    after_verb = text[len(toks[0]):].strip()
    args: dict = {}

    def take_target(required: bool) -> None:
        if rest and _ID.match(rest[0]):
            args["id"] = int(_ID.match(rest.pop(0)).group(1))
            if elements and args["id"] in elements:
                label, cx, cy = elements[args["id"]]
                args["element"], args["x"], args["y"] = label, cx, cy
        if len(rest) >= 2 and _NUM.match(rest[0]) and _NUM.match(rest[1]):
            args["x"], args["y"] = round(float(rest.pop(0))), round(float(rest.pop(0)))
        if required and "id" not in args and "x" not in args:
            raise ToolError("give an element as #N or a position as X Y (0-1000)")

    def take_string(what: str, required: bool = True) -> str | None:
        for i, tok in enumerate(rest):
            if tok.startswith('"'):
                rest.pop(i)
                return _unquote(tok)
        if required:
            raise ToolError(f'put the {what} in double quotes, like "{what}"')
        return None

    if name in ("click", "hover"):
        take_target(required=True)
        for word in (w.lower() for w in rest):
            if name == "click" and word in ("right", "middle", "left"):
                args["button"] = word
            elif name == "click" and word in ("double", "twice", "x2"):
                args["clicks"] = 2
            else:
                raise ToolError(f"unexpected '{word}'")
    elif name == "type":
        take_target(required=False)
        args["text"] = take_string("text")
        for word in (w.lower() for w in rest):
            if word in ("clear", "submit", "enter"):
                args["submit" if word == "enter" else word] = True
            else:
                raise ToolError(f"unexpected '{word}' (only 'clear' and 'submit' may follow the text)")
    elif name == "press":
        if not after_verb:
            raise ToolError("say which key, like 'press Enter'")
        args["keys"] = after_verb.strip('"')
    elif name == "scroll":
        if not rest:
            raise ToolError("say a direction: up, down, left or right")
        args["direction"] = rest.pop(0).lower()
        if rest and _NUM.match(rest[0]):
            args["amount"] = float(rest.pop(0))
        if rest and rest[0].lower() == "at":
            rest.pop(0)
        if rest:
            take_target(required=False)
            args.pop("id", None)
            args.pop("element", None)
        if rest:
            raise ToolError(f"unexpected '{rest[0]}'")
    elif name == "drag":
        if len(rest) != 4 or not all(_NUM.match(t) for t in rest):
            raise ToolError("drag needs four numbers: X1 Y1 X2 Y2")
        args.update(zip(("from_x", "from_y", "to_x", "to_y"), (round(float(t)) for t in rest)))
    elif name == "select_option":
        take_target(required=True)
        args["option"] = take_string("option text")
    elif name in ("navigate", "new_tab"):
        if not rest:
            raise ToolError("give the address")
        args["url"] = _unquote(rest[0]) if rest[0].startswith('"') else rest[0]
    elif name in ("switch_tab", "close_tab"):
        if not rest:
            raise ToolError("give the tab id, like T2")
        args["tab"] = rest[0].strip('"')
    elif name == "dialog":
        if not rest or rest[0].lower() not in ("accept", "dismiss", "ok", "cancel"):
            raise ToolError("say 'dialog accept' or 'dialog dismiss'")
        args["accept"] = rest.pop(0).lower() in ("accept", "ok")
        text_arg = take_string("text", required=False)
        if text_arg is not None:
            args["text"] = text_arg
    elif name == "wait":
        if not rest or not _NUM.match(rest[0]):
            raise ToolError("say how many seconds, like 'wait 1.5'")
        args["seconds"] = float(rest.pop(0))
        until = take_string("text", required=False)
        if until:
            args["until_text"] = until
    elif name in ("ask_user", "answer"):
        key = "question" if name == "ask_user" else "content"
        args[key] = _unquote(after_verb) if after_verb.startswith('"') and after_verb.endswith('"') and len(after_verb) > 1 \
            else after_verb
        if not args[key].strip():
            raise ToolError(f"{verb} needs its text")
    elif rest:
        raise ToolError(f"'{verb}' takes no arguments")
    return name, args


def element_index(obs: dict) -> dict[int, tuple[str, int, int]]:
    """id -> (label, centre x, centre y in 0-1000) for the elements of an observation (for LineParser)."""
    shot, vp = obs.get("shot") or {}, obs.get("viewport") or {}
    w, h = int(shot.get("w") or vp.get("w") or 0), int(shot.get("h") or vp.get("h") or 0)
    out: dict[int, tuple[str, int, int]] = {}
    if not (w and h):
        return out
    for el in obs.get("elements") or []:
        if not isinstance(el.get("id"), int):
            continue
        x, y, bw, bh = (list(el.get("box") or []) + [0, 0, 0, 0])[:4]
        cx = min(COORD_MAX, max(0, to_norm(x + bw / 2, w)))
        cy = min(COORD_MAX, max(0, to_norm(y + bh / 2, h)))
        label = " ".join(str(el.get("name") or "").split())[:80]
        role = el.get("role") or el.get("tag") or "element"
        out[el["id"]] = (f"{label} {role}".strip() if label else str(role), cx, cy)
    return out


@dataclass
class Line:
    """One complete line of a streamed reply: a command ("call", with its parse), or prose to report."""
    raw: str
    kind: str  # "call" | "prose"
    name: str = ""
    arguments: str = ""
    parsed: Parsed | None = None


class LineParser:
    """Feed streamed text; get each complete line back the moment its newline arrives (Freefall's LineParser).

    Thinking blocks and fences are skipped, a quoted ask/answer may span lines, and flush() reads the last line
    only when the reply ended normally (a reply cut at the token limit does not run its half line).
    """

    def __init__(self, shot: Shot | None, elements: dict[int, tuple[str, int, int]] | None = None):
        self.shot, self.elements = shot, elements or {}
        self.buffer = ""
        self.pending = ""  # an ask/answer whose quoted text is still open
        self.thinking = False

    def feed(self, chunk: str) -> list[Line]:
        self.buffer += chunk
        out: list[Line] = []
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            out.extend(self._line(line))
        return out

    def flush(self) -> list[Line]:
        line, self.buffer = self.buffer, ""
        out = self._line(line) if line.strip() else []
        if self.pending:  # the quote never closed: take the text as it is
            text, self.pending = self.pending, ""
            out.extend(self._command(text + '"'))
        return out

    def _line(self, line: str) -> list[Line]:
        if self.pending:
            self.pending += "\n" + line
            if _open_quote(self.pending):
                return []
            text, self.pending = self.pending, ""
            return self._command(text)
        s = line.strip()
        if self.thinking:
            if "</think>" in s:
                self.thinking = False
                s = s.split("</think>", 1)[1].strip()
            else:
                return []
        if s.startswith("<think>"):
            if "</think>" in s:
                s = s.split("</think>", 1)[1].strip()
            else:
                self.thinking = True
                return []
        if not s or s.startswith("```") or s.startswith("# ") or s == "#" or s.startswith("//"):
            return []
        first = _LEAD.sub("", s, count=1).split(" ", 1)[0].lower().rstrip(":")
        if first in ("ask", "ask_user", "answer") and _open_quote(s):
            self.pending = s
            return []
        return self._command(s)

    def _command(self, s: str) -> list[Line]:
        try:
            got = line_to_call(s, self.elements)
        except ToolError as e:
            verb = _LEAD.sub("", s, count=1).split(" ", 1)[0].lower()
            return [Line(raw=s, kind="call", name=LINE_VERBS.get(verb, verb), parsed=Parsed("error", text=f"`{s[:120]}`: {e}"))]
        if got is None:
            return [Line(raw=s, kind="prose")]
        name, args = got
        arguments = json.dumps(args, ensure_ascii=False)
        return [Line(raw=s, kind="call", name=name, arguments=arguments, parsed=parse_call(name, args, self.shot))]
