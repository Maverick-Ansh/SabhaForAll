"""Studio actions: Ira starts, checks and stops work in the other parts of Sabha.

A closed list. She can run only what is named here, each through the same manager the app's own buttons use,
so the rules there (one research run at a time, at most two long searches, the page-watch limits) hold for
her too:

  scout     a long web search (sabha/scout_jobs.py), told to the owner when it ends
  watch     a page watch (sabha/ira_poll.py): pause it to stop
  research  a research run (sabha/research_run.py), instant by default: one short pass over the papers

Four tools: studio_list (what she can run and what is running now), studio_start, studio_status, studio_stop.
Each returns (text for the model, trace fields: summary and a ref the walk-through links to).
"""

from __future__ import annotations

import asyncio
from typing import Any

from .util import ApiError, short

ACTIONS: dict[str, dict[str, str]] = {
    "scout": {"what": "a long web search, wave after wave until the web has nothing new (up to ~10 min); "
                      "the owner is told when it ends",
              "start": "query (what to find), mode (shopping | tech | news | general, optional)",
              "stop": "id: seals what was found so far"},
    "watch": {"what": "a page watch: checks a page on a schedule and tells the owner when it changes",
              "start": "url, match (optional text to look for), notify_on (change | appear | disappear), every_s",
              "stop": "id: pauses the watch"},
    "research": {"what": "a research run over arXiv papers in the owner's taste (one at a time)",
                 "start": "topic (the question, a sentence or more), mode (instant | continuous, default instant), "
                          "hours (continuous only)",
                 "stop": "mode finish (writes the reports with what it has, the default) or now"},
}

_KIND = {"type": "string", "enum": list(ACTIONS)}

STUDIO_TOOLS: list[dict] = [
    {"type": "function", "function": {
        "name": "studio_list",
        "description": "What Ira can run in the other parts of Sabha (long web searches, page watches, research runs) "
                       "and what is running there now.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "studio_start",
        "description": "Start work in another part of Sabha when the owner asks for it: kind scout (a long web search), "
                       "watch (a page watch) or research (a research run over papers). Returns at once with an id; "
                       "the work runs on its own.",
        "parameters": {"type": "object", "properties": {
            "kind": _KIND,
            "query": {"type": "string", "description": "scout: what to find"},
            "mode": {"type": "string", "description": "scout: shopping|tech|news|general; research: instant|continuous"},
            "url": {"type": "string", "description": "watch: the page"},
            "match": {"type": "string", "description": "watch: text to look for"},
            "notify_on": {"type": "string", "enum": ["change", "appear", "disappear"]},
            "every_s": {"type": "integer", "description": "watch: seconds between checks"},
            "topic": {"type": "string", "description": "research: the question of the run"},
            "hours": {"type": "number", "description": "research, continuous: how long"},
        }, "required": ["kind"]}}},
    {"type": "function", "function": {
        "name": "studio_status",
        "description": "How a piece of work started in Sabha is going: kind and id (no id: everything of that kind).",
        "parameters": {"type": "object", "properties": {"kind": _KIND, "id": {"type": "string"}}, "required": ["kind"]}}},
    {"type": "function", "function": {
        "name": "studio_stop",
        "description": "Stop work started in Sabha when the owner asks: a long search (keeps what it found), a page watch "
                       "(paused) or the research run (mode finish writes the reports first, now stops at once).",
        "parameters": {"type": "object", "properties": {
            "kind": _KIND, "id": {"type": "string"}, "mode": {"type": "string", "enum": ["finish", "now"]},
        }, "required": ["kind"]}}},
]
STUDIO_NAMES = {t["function"]["name"] for t in STUDIO_TOOLS}
STUDIO_VERBS: dict[str, tuple[str, str]] = {
    "studio_list": ("Looking at what is running", "Looked at what is running"),
    "studio_start": ("Starting the work", "Started the work"),
    "studio_status": ("Checking on the work", "Checked on the work"),
    "studio_stop": ("Stopping the work", "Stopped the work"),
}


def _kind(args: dict) -> str:
    k = str(args.get("kind") or "").strip().lower()
    if k not in ACTIONS:
        raise ApiError(400, f"kind is one of {', '.join(ACTIONS)}")
    return k


def _job_line(j: dict) -> str:
    st = j.get("stats") or {}
    extra = f", {st.get('rounds', 0)} waves, {st.get('pages_read', 0)} pages" if st else f", {len(j.get('waves') or [])} waves so far"
    why = f", {j['stop_reason']}" if j.get("stop_reason") else ""
    return f"- scout `{j['id']}` **{short(j['query'], 70)}**: {j['status']}{why}{extra}"


def _watch_line(p: dict) -> str:
    focus = f", looking for '{short(p['match'], 40)}'" if p.get("match") else ""
    return (f"- watch `{p['id']}` **{p['label']}** ({p['status']}, every {p['every_s']} s{focus}): "
            f"{p.get('polls', 0)} checks, {p.get('changes', 0)} changes")


def _research_line(st: dict) -> str:
    if st.get("running"):
        return (f"- research mission `{st.get('mission')}` running ({st.get('mode') or 'run'}"
                + (", finishing" if st.get("finishing") else "") + ")")
    if st.get("mission"):
        return f"- research: no run going; the last one (`{st['mission']}`) ended: {st.get('how') or 'finished'}"
    return "- research: no run going"


async def run_studio_tool(ira_mgr, name: str, args: dict) -> tuple[str, dict[str, Any]]:
    hub = ira_mgr.hub
    jobs = getattr(hub, "scout_jobs", None)
    polls = ira_mgr.polls
    runner = getattr(hub, "runner", None)

    if name == "studio_list":
        lines = [f"- **{k}**: {v['what']}. Start with {v['start']}. Stop with {v['stop']}." for k, v in ACTIONS.items()]
        now_lines: list[str] = []
        if jobs is not None:
            now_lines += [_job_line(j) for j in jobs.list() if j["status"] in ("running", "cancelling")]
        now_lines += [_watch_line(p) for p in polls.list() if p["status"] == "active"]
        if runner is not None:
            now_lines.append(_research_line(await asyncio.to_thread(runner.status)))
        n_live = sum(1 for x in now_lines if "running" in x or "(active" in x)
        return ("What I can run:\n" + "\n".join(lines) + "\n\nRunning now:\n" + ("\n".join(now_lines) or "- nothing"),
                {"summary": f"{len(ACTIONS)} kinds of work, {n_live} running"})

    kind = _kind(args)
    if name == "studio_start":
        if kind == "scout":
            if jobs is None:
                raise ApiError(503, "long searches are not available on this box")
            j = jobs.start(str(args.get("query") or ""), mode=str(args.get("mode") or ""), source="ira")
            return (f"Started long search `{j['id']}` on '{j['query']}'. It runs on its own for up to ~10 minutes and the "
                    "owner is told when it ends; do not wait for it.",
                    {"summary": f"Long search {j['id']} started", "ref": {"tab": "ira", "scout_job_id": j["id"]}})
        if kind == "watch":
            body = {k: args[k] for k in ("url", "match", "notify_on", "every_s", "label") if args.get(k) not in (None, "")}
            p = polls.create(body)
            return (f"Page watch `{p['id']}` set on {p['url']}, every {p['every_s']} s"
                    + (f", looking for '{p['match']}' (tell on {p['notify_on']})" if p["match"] else "")
                    + ". The owner is told when it changes.",
                    {"summary": f"Watching {p['label']}", "ref": {"tab": "ira", "page_watch_id": p["id"]}})
        if runner is None:
            raise ApiError(503, "research runs are not available on this box")
        mode = str(args.get("mode") or "instant").lower()
        if mode not in ("instant", "continuous"):
            mode = "instant"
        body: dict[str, Any] = {"topic": str(args.get("topic") or args.get("query") or ""), "mode": mode}
        if mode == "continuous" and args.get("hours"):
            body["hours"] = float(args["hours"])
        try:
            st = await asyncio.to_thread(runner.start, body)
        except ApiError as e:
            if e.status == 409:
                cur = await asyncio.to_thread(runner.status)
                return (f"Research cannot start: {e}. " + _research_line(cur)[2:] + ". Ask the owner whether to stop it first.",
                        {"summary": "Research busy", "ok": False, "ref": {"tab": "research"}})
            raise
        return (f"Research run `{st.get('mission')}` started ({st.get('mode') or mode}): {st.get('title') or body['topic']}. "
                "It runs in the Research tab; the owner can follow it there.",
                {"summary": f"Research {st.get('mission')} started", "ref": {"tab": "research", "mission": st.get("mission")}})

    jid = str(args.get("id") or "").strip()
    if name == "studio_status":
        if kind == "scout":
            if jobs is None:
                raise ApiError(503, "long searches are not available on this box")
            if jid:
                j = jobs.get(jid)
                steps = "\n".join(f"  · {s['msg']}" for s in (j.get("steps") or [])[-4:])
                out = _job_line(j) + (f"\n  latest:\n{steps}" if steps else "") + (f"\n  {j['summary']}" if j.get("summary") else "")
                return out, {"summary": f"{j['id']}: {j['status']}", "ref": {"tab": "ira", "scout_job_id": j["id"]}}
            rows = jobs.list()[:8]
            return ("\n".join(_job_line(j) for j in rows) or "No long searches yet.", {"summary": f"{len(rows)} long search(es)"})
        if kind == "watch":
            if jid:
                p = polls.public(polls.get(jid))
                last = f"\n  last change: {short(p.get('last_summary') or '', 200)}" if p.get("last_summary") else ""
                return _watch_line(p) + last, {"summary": f"{p['label']}: {p['status']}", "ref": {"tab": "ira", "page_watch_id": p["id"]}}
            rows = polls.list()
            return ("\n".join(_watch_line(p) for p in rows) or "No page watches.", {"summary": f"{len(rows)} watch(es)"})
        if runner is None:
            raise ApiError(503, "research runs are not available on this box")
        st = await asyncio.to_thread(runner.status)
        return _research_line(st)[2:], {"summary": "Research " + ("running" if st.get("running") else "idle"),
                                         "ref": {"tab": "research"}}

    if name == "studio_stop":
        if kind == "scout":
            if jobs is None:
                raise ApiError(503, "long searches are not available on this box")
            if not jid:
                raise ApiError(400, "which long search? give its id (studio_status kind=scout lists them)")
            j = jobs.cancel(jid)
            return (f"Stopping long search `{j['id']}`: it seals what it found and the owner gets the report.",
                    {"summary": f"{j['id']}: {j['status']}", "ref": {"tab": "ira", "scout_job_id": j["id"]}})
        if kind == "watch":
            if not jid:
                raise ApiError(400, "which watch? give its id (studio_status kind=watch lists them)")
            p = polls.set_status(jid, "paused")
            return f"Paused page watch `{p['id']}` ({p['label']}).", {"summary": f"Paused {p['label']}",
                                                                     "ref": {"tab": "ira", "page_watch_id": p["id"]}}
        if runner is None:
            raise ApiError(503, "research runs are not available on this box")
        mode = "now" if str(args.get("mode") or "").lower() == "now" else "finish"
        st = await asyncio.to_thread(runner.stop, mode)
        how = "stopped" if not st.get("running") else ("finishing: it writes the reports with what it has" if st.get("finishing") else "still running")
        return f"Research run: {how}.", {"summary": f"Research {how.split(':')[0]}", "ref": {"tab": "research"}}

    raise ApiError(400, f"unknown studio tool {name}")
