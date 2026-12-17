"""Ira v2 Tool-Calling Engine: Multi-step ReAct loop + Cross-Sabha Omniscience + L2 Outward Approval Safety.

Unifies all of Sabha's capabilities under Ira's single executive brain:
- Personal life tools (email, calendar, phone calls, contacts, approvals) via hub.personal with L2 approval gating
- SOTA Web Scout (live multi-engine search + JSON-LD price verification) & Autonomous Adaptive Watches
- Cross-Sabha Omniscience: search analyzed Code Codex repos, inline Code Ideas, and saved Research Paper Study guides
- Letta-style self-editing Memory (`memory_upsert`, `memory_search`), Open Loops / Commitments (`commitment_*`), and Scheduler
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from .personal import NAMES as PERSONAL_NAMES, TOOLS as PERSONAL_TOOLS
from .talk import ChatError, stream_chat, strip_think
from .util import now, short
from .ira_actions import STUDIO_NAMES, STUDIO_TOOLS, STUDIO_VERBS, run_studio_tool

log = logging.getLogger("sabha.ira_tools")

MAX_TOOL_HOPS = 6
TOOL_CALL_TAG_RX = re.compile(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", re.I)

IRA_EXTRA_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "watch_page",
            "description": (
                "Watch ONE web page in near real time (every 30 s to 24 h) and tell the owner the moment it changes. "
                "No model calls per check. Use match to focus on part of the page (a keyword, or /regex/), and "
                "notify_on='appear'/'disappear' for 'tell me when In stock appears' or 'when Sold out goes away'. "
                "For 'cheapest anywhere' style tracking use the adaptive watch task instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "The exact page to watch (http/https)"},
                    "every_s": {"type": "integer", "description": "Seconds between checks, 30..86400 (default 120)"},
                    "match": {"type": "string", "description": "Optional keyword or /regex/ to focus on"},
                    "notify_on": {"type": "string", "enum": ["change", "appear", "disappear"]},
                    "label": {"type": "string", "description": "Short name for alerts"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_scout",
            "description": (
                "Run SOTA live web research & verified price comparison (multi-engine RRF + live page JSON-LD price extraction). "
                "Automatically saves the full report, prices, and See Map into Sabha's Web Scout sidebar. "
                "Use depth='quick' for fast answers (~10s) or 'deep' for 2-round gap-checked comparisons. "
                "depth='extended' is a long search (up to 8 waves, ~10 min) that runs on its own: you get a receipt "
                "at once and the owner is told when it is done; use it when they ask for a thorough or long search."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to search or compare live on the web"},
                    "mode": {"type": "string", "enum": ["", "shopping", "tech", "news", "general"]},
                    "depth": {"type": "string", "enum": ["quick", "deep", "extended"]},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_web_scouts",
            "description": "List or search previously saved Web Scout searches & lowest verified prices.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional keyword filter"},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "start_watch",
            "description": (
                "Start an ongoing Autonomous Adaptive Watch where Ira decides when & what to check next "
                "(e.g., track price drops, stock availability, new AI papers/releases) and alerts the owner only on real changes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "What to watch, including any target price or condition"},
                    "mode": {"type": "string", "enum": ["", "shopping", "tech", "news", "general"]},
                    "target_price": {"type": "string", "description": "Optional numeric target price (e.g. '20000')"},
                },
                "required": ["goal"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_codex",
            "description": (
                "Search across all analyzed Code Codex repositories (files, code blocks, architecture summaries, and inline Code Ideas). "
                "Use this whenever the owner asks about their codebase, functions, bugs, or saved code ideas."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keywords, symbol, file name, or concept to search"},
                    "job_id": {"type": "string", "description": "Optional specific Codex job id"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_codex_ideas",
            "description": "Retrieve all inline Code Ideas / annotations the owner wrote across their Code Codex repositories.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "Optional specific Codex job id"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_studies",
            "description": "List or search saved Research Paper Study guides (Atlas, Vernier, Lantern, Horizon) analyzed in Sabha.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional keyword or paper title filter"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_upsert",
            "description": (
                "Self-edit the owner's persistent memory mid-conversation (Letta pattern). "
                "Save durable facts, preferences, people, project context, or learned rules/corrections (use rules.md for style/behavior corrections)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "enum": ["profile.md", "preferences.md", "people.md", "projects.md", "habits.md", "rules.md"],
                    },
                    "line": {"type": "string", "description": "Concise bullet fact to add, or phrase to prune"},
                    "action": {"type": "string", "enum": ["add", "prune"]},
                },
                "required": ["file", "line"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_search",
            "description": "Search the owner's personal memory files and open commitments using TF-IDF + recency ranking.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "commitment_add",
            "description": (
                "Track an Open Loop / Commitment so nothing falls through the cracks — either something the owner "
                "promised to do (owner='me') or something they are waiting on from someone else (owner='other')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Crisp description of the commitment"},
                    "owner": {"type": "string", "enum": ["me", "other"]},
                    "counterparty": {"type": "string", "description": "Person or org involved (optional)"},
                    "due_text": {"type": "string", "description": "Optional local due time like 'today 18:00', 'tomorrow 10:00', or 'Friday'"},
                    "notes": {"type": "string"},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "commitment_list",
            "description": "List the owner's open loops / commitments (mine and waiting-on-others).",
            "parameters": {
                "type": "object",
                "properties": {"status": {"type": "string", "enum": ["open", "done", "all"]}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "commitment_done",
            "description": "Mark an open commitment as completed by its id (e.g. cm_xxxx).",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_task",
            "description": "Schedule a timed reminder, recurring routine, calendar event, or background Sabha task.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "kind": {"type": "string", "enum": ["reminder", "errand", "watch", "calendar", "code", "paper", "research"]},
                    "prompt": {"type": "string"},
                    "when_text": {"type": "string", "description": "Local time e.g. 'today 20:00' or 'tomorrow 09:00'"},
                    "delay_minutes": {"type": "number"},
                    "recur": {"type": "string", "enum": ["once", "hourly", "daily", "weekly", "adaptive"]},
                },
                "required": ["title"],
            },
        },
    },
]

ALL_IRA_TOOLS: list[dict] = list(PERSONAL_TOOLS) + IRA_EXTRA_TOOLS + STUDIO_TOOLS


# What each tool is doing, in words the owner reads in the live walk-through (running / done).
TOOL_VERBS: dict[str, tuple[str, str]] = {
    "check_email": ("Checking your inbox", "Checked your inbox"),
    "read_email": ("Reading an email", "Read the email"),
    "send_email": ("Drafting the email", "Email staged"),
    "agenda": ("Reading your calendar", "Read your calendar"),
    "add_event": ("Adding the event", "Event handled"),
    "call_phone": ("Placing the call", "Call handled"),
    "contacts": ("Looking up contacts", "Looked up contacts"),
    "save_contact": ("Saving the contact", "Contact saved"),
    "approvals": ("Checking approvals", "Checked approvals"),
    "message_me": ("Messaging you", "Message sent to you"),
    "web_scout": ("Searching the web", "Searched the web"),
    "watch_page": ("Setting up a page watch", "Watching the page"),
    "list_web_scouts": ("Listing saved searches", "Listed saved searches"),
    "start_watch": ("Setting up a watch", "Watch scheduled"),
    "search_codex": ("Searching your code", "Searched your code"),
    "list_codex_ideas": ("Listing code ideas", "Listed code ideas"),
    "search_studies": ("Searching your papers", "Searched your papers"),
    "memory_upsert": ("Writing to memory", "Saved to memory"),
    "memory_search": ("Searching memory", "Searched memory"),
    "commitment_add": ("Recording the commitment", "Commitment recorded"),
    "commitment_list": ("Listing open loops", "Listed open loops"),
    "commitment_done": ("Closing the loop", "Loop closed"),
    "schedule_task": ("Scheduling the task", "Task scheduled"),
    **STUDIO_VERBS,
}


def tool_label(name: str, raw_args: Any = None, *, done: bool = False, ok: bool = True) -> str:
    """Short public label for a tool step: the verb plus the obvious argument (query, title), never secrets."""
    verbs = TOOL_VERBS.get(name, (f"Running {name}", f"Ran {name}"))
    label = verbs[1] if done and ok else (f"{verbs[0]} failed" if done else verbs[0])
    args = _parse_args(raw_args) if raw_args is not None else {}
    hint = ""
    for key in ("query", "goal", "title", "name", "file"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            hint = v.strip()
            break
    if hint and name not in ("send_email", "call_phone", "read_email"):  # never echo message content or numbers
        label += f" · {short(hint, 60)}"
    return label


def _parse_args(raw_args: Any) -> dict:
    if isinstance(raw_args, dict):
        return raw_args
    s = str(raw_args or "").strip()
    if not s:
        return {}
    try:
        d = json.loads(s)
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _extract_inline_tool_calls(text: str) -> tuple[str, list[dict]]:
    """Fallback parser for models that emit <tool_call>{...}</tool_call> in content."""
    found: list[dict] = []
    if not text or "<tool_call>" not in text.lower():
        return text, found
    for m in TOOL_CALL_TAG_RX.finditer(text):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("name"):
            found.append({
                "id": f"tc_{len(found) + 1}",
                "name": str(obj["name"]),
                "arguments": json.dumps(obj.get("arguments") or {}),
            })
    cleaned = TOOL_CALL_TAG_RX.sub("", text).strip()
    return cleaned, found


def _search_codex_sync(hub, query: str, job_id: str = "") -> tuple[str, dict]:
    cx = getattr(hub, "codex", None)
    if not cx:
        return "Code Codex is unavailable.", {"hits": 0}
    terms = [t for t in re.findall(r"[a-z0-9_./-]{2,}", (query or "").lower())]
    jobs_map = getattr(cx, "jobs", {}) or {}
    target_jobs = [jobs_map[job_id]] if (job_id and job_id in jobs_map) else list(jobs_map.values())
    if not target_jobs:
        listed = cx.list().get("jobs") or []
        if listed:
            lines = [f"- `{j['id']}` {j.get('title')} ({j.get('status')}, cloud={j.get('in_cloud')})" for j in listed[:8]]
            return "Codex jobs available (pull one in Code tab to inspect lines):\n" + "\n".join(lines), {"hits": len(listed)}
        return "No Code Codex jobs found yet.", {"hits": 0}

    hits: list[tuple[int, str]] = []
    for job in target_jobs[:6]:
        jid = job.get("id", "")
        title = job.get("title") or jid
        # 1) Search inline ideas first (highest signal!)
        for note in (job.get("notes") or []):
            blob = f"{note.get('text','')} {note.get('file','')} {note.get('kind','')} {note.get('snippet','')}".lower()
            sc = 10 + sum(3 for t in terms if t in blob) if (not terms or any(t in blob for t in terms)) else 0
            if sc > 0:
                loc = f"{note.get('file','')}:{note.get('line_start','')}" if note.get("file") else "repo"
                hits.append((sc, f"[IDEA · {title} · {loc} · {note.get('kind','idea')}] {short(note.get('text',''), 180)}"))
        # 2) Search blocks & files
        for blk in (job.get("blocks") or [])[:600]:
            blob = f"{blk.get('title','')} {blk.get('summary','')} {blk.get('file','')} {blk.get('kind','')}".lower()
            sc = sum(2 for t in terms if t in blob) if terms else 1
            if sc > 0:
                loc = f"{blk.get('file','')}:{blk.get('start_line','')}-{blk.get('end_line','')}"
                hits.append((sc, f"[BLOCK · {title} · {loc}] {blk.get('title','')}: {short(blk.get('summary',''), 150)}"))
        for f in (job.get("files") or [])[:300]:
            fp = f.get("path") or ""
            if not terms or any(t in fp.lower() for t in terms):
                hits.append((2, f"[FILE · {title}] {fp} ({f.get('lines_total', f.get('lines', 0))} lines)"))

    hits.sort(key=lambda x: -x[0])
    top = [line for _, line in hits[:14]]
    if not top:
        return f"No Codex matches for '{query}' across {len(target_jobs)} repo(s).", {"hits": 0}
    return f"Codex matches for '{query}' ({len(hits)} total, showing top {len(top)}):\n" + "\n".join(top), {"hits": len(hits)}


def _list_codex_ideas_sync(hub, job_id: str = "") -> tuple[str, dict]:
    cx = getattr(hub, "codex", None)
    if not cx:
        return "Code Codex is unavailable.", {"count": 0}
    jobs_map = getattr(cx, "jobs", {}) or {}
    target_jobs = [jobs_map[job_id]] if (job_id and job_id in jobs_map) else list(jobs_map.values())
    rows = []
    for job in target_jobs:
        title = job.get("title") or job.get("id")
        for n in (job.get("notes") or []):
            loc = f"{n.get('file','')}:{n.get('line_start','')}" if n.get("file") else "general"
            rows.append(f"- [{title} · {n.get('kind','idea')} · {loc}] {short(n.get('text',''), 200)}")
    if not rows:
        return "No inline Code Ideas saved yet across your Codex repos.", {"count": 0}
    return f"Saved Code Ideas ({len(rows)}):\n" + "\n".join(rows[:25]), {"count": len(rows)}


def _search_studies_sync(hub, query: str = "") -> tuple[str, dict]:
    st = getattr(hub, "study", None)
    if not st:
        return "Research Study library is unavailable.", {"count": 0}
    listed = st.list() or []
    q = (query or "").strip().lower()
    matched = [s for s in listed if not q or q in f"{s.get('title','')} {s.get('id','')} {s.get('status','')}".lower()]
    if not matched:
        return f"No saved Research Paper studies matching '{query}'." if q else "No Research Paper studies saved yet.", {"count": 0}
    lines = []
    for s in matched[:10]:
        sid = s.get("id", "")
        extra = ""
        try:
            full = st.studies.get(sid) if hasattr(st, "studies") else None
            if full:
                guides = full.get("guides") or {}
                atlas = (guides.get("atlas") or {}).get("text") or ""
                if atlas:
                    extra = " — " + short(atlas.replace("\n", " "), 160)
        except Exception:
            pass
        lines.append(f"- `{sid}` **{s.get('title') or sid}** ({s.get('status','ready')}){extra}")
    return f"Saved Research Paper Studies ({len(matched)}):\n" + "\n".join(lines), {"count": len(matched)}


class _SubSteps:
    """Progress inside one tool call, drawn as indented rows under it: each new phase finishes the last."""

    def __init__(self, turn, parent: str):
        self.turn, self.parent, self.n, self.cur = turn, parent, 0, None

    def __call__(self, label: str, detail: dict | None = None) -> None:
        self.close(True)
        self.n += 1
        self.cur = f"{self.parent}.{self.n}"
        d = {k: v for k, v in (detail or {}).items() if k in ("phase", "round", "queries", "domains", "gap", "sources", "pages", "found")}
        self.turn.step(self.cur, label, "running", kind="sub", parent=self.parent, detail=d or None)

    def close(self, ok: bool) -> None:
        if self.cur:
            self.turn.step(self.cur, "", "succeeded" if ok else "failed")
            self.cur = None


def _sub_steps(turn, parent: str) -> _SubSteps:
    reg = turn.__dict__.setdefault("_sub_steps", {})
    if parent not in reg:
        reg[parent] = _SubSteps(turn, parent)
    return reg[parent]


async def execute_ira_tool(ira_mgr, name: str, raw_args: Any, progress=None) -> tuple[str, dict]:
    """Execute one Ira tool safely and return (tool_output_text, trace_entry)."""
    args = _parse_args(raw_args)
    hub = ira_mgr.hub
    t0 = now()
    trace: dict[str, Any] = {
        "tool": name,
        "args": {k: short(str(v), 90) for k, v in args.items()},
        "ok": True,
        "summary": "",
        "needs_approval": False,
    }
    try:
        # 1) Personal life tools (email, calendar, phone, contacts, approvals, message_me)
        if name in PERSONAL_NAMES:
            if not getattr(hub, "personal", None):
                out = "Personal connectors are unavailable on this box."
                trace["ok"] = False
            else:
                out, meta = await asyncio.to_thread(hub.personal.run_tool, name, args, "ira")
                if isinstance(meta, dict):
                    if meta.get("approval_id") or meta.get("waiting_approval") or "waiting for your approval" in str(out).lower() or "waiting for the owner" in str(out).lower():
                        trace["needs_approval"] = True
                        if meta.get("approval_id"):
                            trace["approval_id"] = meta["approval_id"]
            if "approval" in str(out).lower() and ("/approve" in str(out).lower() or "waiting" in str(out).lower()):
                trace["needs_approval"] = True
            trace["summary"] = short(str(out).replace("\n", " "), 140)
            return str(out)[:4500], trace

        # 2) Work in the other parts of Sabha (a closed list: sabha/ira_actions.py)
        if name in STUDIO_NAMES:
            out, extra = await run_studio_tool(ira_mgr, name, args)
            trace.update(extra)
            return out[:4500], trace

        # 3) SOTA Web Scout & Watches
        if name == "web_scout":
            q = str(args.get("query") or "").strip()
            if not q:
                trace["ok"] = False
                return "web_scout requires a non-empty query.", trace
            depth = str(args.get("depth") or "").lower()
            if depth == "extended" and getattr(hub, "scout_jobs", None) is not None:
                job = hub.scout_jobs.start(q, mode=str(args.get("mode") or ""), source="ira")
                trace["ref"] = {"tab": "ira", "scout_job_id": job["id"]}
                trace["summary"] = f"Long search started ({job['id']}): up to 8 waves, ~10 min"
                return (f"Started a long search `{job['id']}` on '{q}': it searches wave after wave until the web has "
                        "nothing new, for up to about 10 minutes, and the owner is told here and on their phone when it "
                        "is done. Tell them it is running; do not wait for it."), trace
            depth = "deep" if depth in ("deep", "extended") else "quick"
            rec = await hub.web_research.run(
                q,
                mode=str(args.get("mode") or ""),
                depth=depth,
                max_rounds=2 if depth == "deep" else 1,
                owner_context=ira_mgr.memory.context_for(q, max_chars=700),
                save=True,
                progress_cb=progress,
            )
            st = rec.get("stats") or {}
            offers = rec.get("offers") or []
            top = offers[0] if offers else None
            trace["ref"] = {"tab": "ira", "web_scout_id": rec["id"]}
            trace["summary"] = (
                f"Best: {top.get('price_raw') or top.get('price')} @ {top.get('merchant')} ({len(offers)} offers, saved {rec['id']})"
                if top else f"{st.get('pages_read', 0)} live pages · {st.get('urls_scanned', 0)} URLs (saved {rec['id']})"
            )
            out = (
                f"Saved Web Scout run `{rec['id']}` ({st.get('rounds', 1)} round, {st.get('urls_scanned', 0)} URLs, "
                f"{st.get('pages_read', 0)} live pages, {len(offers)} verified offers).\n\n"
                + str(rec.get("report") or "")
            )
            return out[:4800], trace

        if name == "watch_page":
            p = ira_mgr.polls.create(args if isinstance(args, dict) else {})
            first = await ira_mgr.polls.poll(ira_mgr.polls.get(p["id"]))
            seen = ("found the match" if first.get("present") else "match not on the page yet") if p["match"] else "baseline saved"
            if first.get("status") == "error":
                seen = f"first check failed ({first.get('error')}); will retry with backoff"
            trace["ref"] = {"tab": "ira", "page_watch_id": p["id"]}
            trace["summary"] = f"Watching {p['label']} every {p['every_s']} s · {seen}"
            return (f"Page watch `{p['id']}` set on {p['url']} every {p['every_s']} s"
                    + (f", focused on '{p['match']}' (notify on {p['notify_on']})" if p["match"] else "")
                    + f". First check: {seen}. The owner is told the moment it changes."), trace

        if name == "list_web_scouts":
            runs = hub.web_research.list()
            q = str(args.get("query") or "").strip().lower()
            lim = max(1, min(15, int(args.get("limit") or 8)))
            matched = [r for r in runs if not q or q in f"{r.get('query','')} {r.get('mode','')} {r.get('summary','')}".lower()][:lim]
            if not matched:
                out = "No saved Web Scout searches found."
            else:
                lines = []
                for r in matched:
                    top = r.get("top_offer")
                    p = f" | Best: {top.get('price_raw') or top.get('price')} @ {top.get('merchant')}" if top else ""
                    lines.append(f"- `{r['id']}` **{r['query']}** ({r.get('mode')}){p}")
                out = f"Saved Web Scout runs ({len(matched)}):\n" + "\n".join(lines)
            trace["summary"] = f"{len(matched)} saved scout(s)"
            return out, trace

        if name == "start_watch":
            goal = str(args.get("goal") or "").strip()
            if not goal:
                trace["ok"] = False
                return "start_watch requires a goal.", trace
            created = ira_mgr.create_watch({
                "goal": goal,
                "mode": str(args.get("mode") or ""),
                "target_price": args.get("target_price"),
            })
            w = created.get("watch") or {}
            trace["ref"] = {"tab": "ira", "task_id": created["id"]}
            trace["summary"] = f"Watch {created['id']} started ({w.get('mode', 'auto')})"
            out = (
                f"Autonomous Watch `{created['id']}` created for: **{created['title']}** "
                f"(mode={w.get('mode')}, target={w.get('target_price') or 'auto'}). "
                f"Ira is running the baseline check now and will decide when to re-poll automatically."
            )
            return out, trace

        # 3) Cross-Sabha Omniscience
        if name == "search_codex":
            out, meta = await asyncio.to_thread(_search_codex_sync, hub, str(args.get("query") or ""), str(args.get("job_id") or ""))
            trace["summary"] = f"{meta.get('hits', 0)} Codex hit(s)"
            return out[:4500], trace

        if name == "list_codex_ideas":
            out, meta = await asyncio.to_thread(_list_codex_ideas_sync, hub, str(args.get("job_id") or ""))
            trace["summary"] = f"{meta.get('count', 0)} Code Idea(s)"
            return out[:4500], trace

        if name == "search_studies":
            out, meta = await asyncio.to_thread(_search_studies_sync, hub, str(args.get("query") or ""))
            trace["summary"] = f"{meta.get('count', 0)} Study paper(s)"
            return out[:4500], trace

        # 4) Self-editing Memory, Commitments & Scheduler
        if name == "memory_upsert":
            fn = str(args.get("file") or "preferences.md")
            line = str(args.get("line") or "").strip()
            act = str(args.get("action") or "add").lower()
            if act == "prune":
                n = ira_mgr.memory.prune_matching(fn, line)
                out = f"Pruned {n} line(s) matching '{line}' from {fn}."
                trace["note"] = {"status": "removed" if n else "unchanged", "file": fn}
            else:
                changed = ira_mgr.memory.add_line(fn, line)
                out = f"Saved to {fn}: {line}" if changed else f"Already present in {fn}."
                # The receipt for the writing animation: only a committed write is ever drawn as ink.
                trace["note"] = {"status": "saved" if changed else "duplicate", "file": fn,
                                 "text": short(line.lstrip("-* ").strip(), 240)}
            ira_mgr.backup_soon()
            trace["summary"] = short(out, 100)
            return out, trace

        if name == "memory_search":
            hits = ira_mgr.memory.search_memory(str(args.get("query") or ""), limit=10)
            if not hits:
                out = "No matching memory facts or commitments found."
            else:
                out = "Memory matches:\n" + "\n".join(f"- [{h['source']}] {h['text']}" for h in hits)
            trace["summary"] = f"{len(hits)} memory hit(s)"
            return out, trace

        if name == "commitment_add":
            due_text = str(args.get("due_text") or "").strip()
            due_ts = 0.0
            if due_text:
                from .ira import _parse_when
                due_ts = _parse_when(due_text, 0, ira_mgr.owner_tz())
            cm = ira_mgr.memory.add_commitment(
                str(args.get("title") or ""),
                owner=str(args.get("owner") or "me"),
                counterparty=str(args.get("counterparty") or ""),
                due_ts=due_ts,
                due_text=due_text,
                notes=str(args.get("notes") or ""),
                source="ira_tool",
            )
            ira_mgr.backup_soon()
            trace["summary"] = f"Tracked {cm['id']}: {short(cm['title'], 60)}"
            return f"Open commitment tracked (`{cm['id']}`): **{cm['title']}** (owner={cm['owner']}, due={cm.get('due_text') or 'unset'}).", trace

        if name == "commitment_list":
            rows = ira_mgr.memory.list_commitments(str(args.get("status") or "open"))
            if not rows:
                out = "No matching commitments."
            else:
                lines = []
                for c in rows[:15]:
                    who = f" [waiting on {c['counterparty']}]" if c.get("owner") == "other" and c.get("counterparty") else ""
                    due = f" · due {c['due_text']}" if c.get("due_text") else ""
                    lines.append(f"- `{c['id']}` ({c['status']}) {c['title']}{who}{due}")
                out = f"Commitments ({len(rows)}):\n" + "\n".join(lines)
            trace["summary"] = f"{len(rows)} commitment(s)"
            return out, trace

        if name == "commitment_done":
            cm = ira_mgr.memory.complete_commitment(str(args.get("id") or ""))
            ira_mgr.backup_soon()
            trace["summary"] = f"Completed {cm['id']}"
            return f"Marked commitment `{cm['id']}` (**{cm['title']}**) as done.", trace

        if name == "schedule_task":
            title = str(args.get("title") or "").strip()
            created = ira_mgr.create_task({
                "title": title,
                "kind": str(args.get("kind") or "reminder"),
                "prompt": str(args.get("prompt") or title),
                "when_text": str(args.get("when_text") or ""),
                "delay_minutes": args.get("delay_minutes") or 0,
                "recur": str(args.get("recur") or "once"),
            })
            trace["ref"] = {"tab": "ira", "task_id": created["id"]}
            trace["summary"] = f"Scheduled {created['id']} ({created['kind']})"
            return f"Scheduled task `{created['id']}` (**{created['title']}**, status={created['status']}).", trace

        trace["ok"] = False
        trace["summary"] = f"Unknown tool: {name}"
        return f"Unknown tool '{name}'.", trace
    except Exception as e:
        log.warning("ira tool %s failed: %s", name, e)
        trace["ok"] = False
        trace["summary"] = short(str(e), 120)
        return f"Tool {name} failed: {e}", trace
    finally:
        trace["ms"] = int((now() - t0) * 1000)


async def run_ira_agent_loop(
    ira_mgr,
    system_prompt: str,
    user_prompt: str,
    *,
    max_hops: int = MAX_TOOL_HOPS,
    max_tokens: int = 1100,
    temperature: float = 0.35,
    turn=None,
) -> tuple[str, list[dict]]:
    """Bounded ReAct tool-calling loop for Ira using Sabha's live LLM (vLLM/OpenAI/Anthropic).

    With a live `turn`, answer text is published as it streams (through ira_turns.SafeText, which never lets
    hidden reasoning or tool markup out) and each model hop and tool call is a visible step."""
    model = ira_mgr._pick_model()
    if not model or model.get("kind") == "mock" or getattr(ira_mgr.hub.cfg, "demo", False):
        return "", []

    req_model = {**model, "extra_body": {**(model.get("extra_body") or {}), "chat_template_kwargs": {"enable_thinking": False},
                                         "temperature": temperature}}

    def on_piece(kind: str, piece: str) -> None:
        if turn is not None and kind == "text" and piece:
            turn.mark("first_token")
            turn.publish(piece)
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    traces: list[dict] = []
    final_text = ""

    for hop in range(max_hops):
        calls: list[dict] = []
        if turn is not None:
            turn.step(f"hop{hop}", "Thinking" if hop == 0 else "Reading the results", kind="model")
        try:
            text, _, _ = await stream_chat(
                ira_mgr.hub.http,
                req_model,
                messages,
                on_piece=on_piece,
                tools=ALL_IRA_TOOLS if hop < max_hops - 1 else None,
                calls=calls,
                max_tokens=max_tokens,
                timeout_s=150,
            )
        except ChatError as e:
            # Some local servers reject `tools` if tool-call parser isn't enabled; retry cleanly once without tools
            published = turn is not None and turn.model_text()  # the acknowledgement alone is not an answer
            if hop == 0 and not published and ("tool" in str(e).lower() or "400" in str(e)):
                log.info("ira tool loop falling back to plain completion: %s", e)
                try:
                    text, _, _ = await stream_chat(
                        ira_mgr.hub.http, req_model, messages, on_piece=on_piece, max_tokens=max_tokens, timeout_s=150
                    )
                    if turn is not None:
                        turn.end_hop()
                        turn.step(f"hop{hop}", "Answered", "succeeded")
                    return strip_think(text).strip(), traces
                except ChatError:
                    return "", traces
            log.warning("ira tool loop error on hop %d: %s", hop, e)
            if turn is not None:
                turn.end_hop()
                turn.step(f"hop{hop}", "The model stopped", "failed")
            return final_text, traces

        if turn is not None:
            turn.end_hop()
        clean = strip_think(text).strip()
        if not calls:
            clean, inline_calls = _extract_inline_tool_calls(clean)
            calls.extend(inline_calls)

        if not calls:
            # Guard against 9B models emitting only a bare acting cue like "[searching]" instead of invoking a tool
            bare = re.sub(r"\[[a-zA-Z0-9 _-]{1,24}\]", "", clean).strip()
            if hop < max_hops - 2 and len(bare) < 8 and not traces:
                messages.append({"role": "assistant", "content": clean or "[thinking]"})
                messages.append({
                    "role": "user",
                    "content": (
                        "Do not reply with only a bracketed tag like [searching]. "
                        "If live info, products, prices, or actions are needed, invoke the matching tool (e.g. web_scout) right now; "
                        "otherwise give a complete, helpful answer."
                    ),
                })
                continue
            final_text = clean
            if turn is not None:
                turn.step(f"hop{hop}", "Answered", "succeeded")
            break
        if turn is not None:
            turn.step(f"hop{hop}", f"Decided on {len(calls[:4])} action{'s' if len(calls[:4]) != 1 else ''}", "succeeded")

        # Append assistant message with tool calls
        asst_tool_calls = []
        for idx, c in enumerate(calls[:4]):
            tc_id = c.get("id") or f"call_{hop}_{idx}"
            asst_tool_calls.append({
                "id": tc_id,
                "type": "function",
                "function": {"name": c["name"], "arguments": c.get("arguments") or "{}"},
            })
        messages.append({"role": "assistant", "content": clean or "", "tool_calls": asst_tool_calls})

        # Execute tool calls (sequentially for safety on state mutations, fast for reads)
        for tc in asst_tool_calls:
            fn = tc["function"]["name"]
            if turn is not None:
                turn.step(tc["id"], tool_label(fn, tc["function"]["arguments"]), kind="tool", tool=fn)
            out_txt, tr = await execute_ira_tool(ira_mgr, fn, tc["function"]["arguments"],
                                                 progress=_sub_steps(turn, tc["id"]) if turn is not None else None)
            if turn is not None:
                _sub_steps(turn, tc["id"]).close(bool(tr.get("ok", True)))
            traces.append(tr)
            if turn is not None and isinstance(tr.get("note"), dict):
                note = tr.pop("note")
                turn.emit("ira.note", {"op_id": tc["id"], **note})
            if turn is not None:
                state = "waiting" if tr.get("needs_approval") else ("succeeded" if tr.get("ok") else "failed")
                turn.step(tc["id"], tool_label(fn, tc["function"]["arguments"], done=True, ok=tr.get("ok", True)), state,
                          summary=short(tr.get("summary") or "", 160) or None, ref=tr.get("ref"),
                          approval_id=tr.get("approval_id"))
            messages.append({"role": "tool", "tool_call_id": tc["id"], "name": fn, "content": out_txt})

    return final_text, traces
