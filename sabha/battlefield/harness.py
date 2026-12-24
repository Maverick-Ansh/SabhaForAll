"""BattleField Harnesses with native Sabha World Model (ADITI SWM) Gating & Live WebSearch v3.

    bare      transparent harness with SWM energy gating, Q2 blindspot tracking,
              and native zero-key Sabha WebSearch v3 (`websearch`, `papers`, `webread`)
    deepseek  DeepSeek Harness (`dsh`), unmodified, routed through BattleField wire proxy
    sakana    Sakana Code (`sakana`), unmodified, routed through BattleField wire proxy
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import time

from .box import kill
from .wire import bash_block, parse

KINDS = {
    "bare": "Bare (SWM-Gated + WebSearch)",
    "deepseek": "DeepSeek Harness",
    "sakana": "Sakana Code",
}

OPEN = "<|im_end|>\n<|im_start|>user\n<tool_response>\n"
CLOSE = "</tool_response>"

BARE = """You are {name}. You can talk, search the live web, read web pages/papers, and run shell commands in {cwd}.

If a message only needs an answer you already know with high confidence, answer directly in polished Markdown.

Whenever you need current 2025/2026 facts, research papers, benchmarks, or anything done, write one bash block:

```bash
websearch "your search query"
```
or
```bash
papers "arxiv or research topic"
```
or
```bash
webread "https://example.com/article"
```
or any shell command. One block per turn; it runs immediately and returns the output. Every block starts in the same folder; files stay, shell variables do not. To write a file, use cat with a quoted heredoc.

Verify with websearch or shell commands whenever you are unsure. When looking up multiple people, companies, or distinct topics, run a focused `websearch` for each separately so results stay sharp. When finished, answer in polished Markdown without a bash block."""

TEAM = """

You lead a small team that shares this folder. To hand someone a job, run ask in your shell:

```bash
ask NAME "what you want, with everything they need to know"
```

It waits and prints their answer. They cannot see your conversation.
Your team: {team}"""


def installed(kind: str) -> bool:
    if kind == "bare":
        return True
    bin_name = {"deepseek": "dsh", "sakana": "sakana"}[kind]
    return shutil.which(bin_name, path=_path()) is not None


def _path():
    return "/opt/bw/bin:/opt/node/bin:" + os.environ.get("PATH", "")


def make(kind: str, actor):
    return {"bare": Bare, "deepseek": DeepSeek, "sakana": Sakana}[kind](actor)


def team_note(actor) -> str:
    if actor.role != "lead":
        return ""
    team = ", ".join(f"{a['name']} ({a['model'].split('/')[-1]})" for a in actor.run.meta["actors"][1:])
    return TEAM.format(team=team)


class Base:
    def __init__(self, actor):
        self.a = actor

    def env(self) -> dict:
        return {"BW_KEY": self.a.key, "BW_URL": self.a.run.arena.url, "BW_MODEL": self.a.model}


class Bare(Base):
    """Transparent SWM-gated harness with built-in Sabha In-House v3 WebSearch."""

    MAX_TURNS = 40

    def __init__(self, actor):
        super().__init__(actor)
        self.messages: list[dict] = []

    async def _maybe_builtin_web(self, cmd: str, call_id: str) -> str | None:
        """Intercept `websearch`, `papers`, and `webread` directly through Sabha's 16-provider v3 engine."""
        first_line = cmd.strip().splitlines()[0].strip() if cmd.strip() else ""
        if "\n" in cmd.strip():
            return None
        m = re.match(r"^(websearch|papers|webread)\s+(.+)$", first_line)
        if not m:
            return None
        tool, raw_arg = m.group(1), m.group(2).strip()
        try:
            parts = shlex.split(raw_arg)
            arg = " ".join(p for p in parts if not p.startswith("--")).strip() or raw_arg.strip("\"'")
        except ValueError:
            arg = raw_arg.strip("\"'")
        if not arg:
            return "(empty query)"

        a = self.a
        hub = a.run.arena.hub
        t0 = time.perf_counter()
        a.log("run", c=call_id, cmd=first_line, start=True)

        if tool == "webread":
            from .. import webtools

            try:
                page = await asyncio.to_thread(webtools.fetch_live_page, arg, max_chars=6000)
                text = (page.get("text") or "")[:6000] if isinstance(page, dict) else str(page)[:6000]
                ms = int((time.perf_counter() - t0) * 1000)
                a.log("web", c=call_id, query=arg, queries=[arg], intent="webread", engines=["webread"],
                      fetched=1, dropped=0, elapsed_ms=ms,
                      sources=[{"title": (page.get("title") if isinstance(page, dict) else arg)[:90], "url": arg,
                                "domain": webtools.domain_of(arg), "utility": 0.9, "verdict": "high_value", "snippet": text[:200]}])
                a.log("run", c=call_id, out=text[:2000], code=0, ms=ms)
                return text or "(empty page)"
            except Exception as e:
                ms = int((time.perf_counter() - t0) * 1000)
                a.log("run", c=call_id, out=f"webread error: {e}", code=1, ms=ms)
                return f"webread error: {e}"

        from ..agent_search import AgentSearch

        runner = AgentSearch(hub.cfg.data_dir, atlas_path=hub.web_research.atlas.path)
        runner.engine = hub.web_research.engine
        runner.atlas = hub.web_research.atlas
        q_eff = f"arxiv paper {arg}" if tool == "papers" else arg
        res = await asyncio.to_thread(runner.search, q_eff, include_web=True, include_github_atlas=True, limit=8)
        atoms = res.get("atoms") or []
        ms = int((time.perf_counter() - t0) * 1000)
        lines = [f"[Sabha WebSearch v3 · {len(atoms)} grounded results in {ms}ms across {', '.join(res.get('engines') or ['v3'])}]"]
        for i, x in enumerate(atoms[:8], 1):
            lines.append(f"[{i}] {x.get('title') or x.get('url')} ({x.get('url') or ''})")
            snip = (x.get("excerpt") or x.get("passage") or x.get("snippet") or "").strip()
            if snip:
                lines.append("    " + snip[:520].replace("\n", " "))
        out = "\n".join(lines)
        a.log(
            "web", c=call_id, query=arg, queries=[q_eff],
            initiator="Model Autonomous Tool Call",
            intent="research_paper" if tool == "papers" else "agent_search",
            engines=res.get("engines") or [], fetched=len(atoms), dropped=0, elapsed_ms=ms,
            injected_text=out[:4500],
            sources=[
                {
                    "title": (x.get("title") or "")[:110],
                    "url": x.get("url") or "",
                    "domain": x.get("domain") or "",
                    "via": x.get("via") or x.get("kind") or "web",
                    "utility": round(float(x.get("utility") or x.get("score") or 0.8), 2),
                    "verdict": "high_value",
                    "snippet": (x.get("excerpt") or x.get("passage") or x.get("snippet") or "")[:360],
                }
                for x in atoms[:8]
            ],
        )
        a.log("run", c=call_id, out=out[:5000], code=0, ms=ms)
        return out

    def _compact_if_needed(self) -> None:
        """In Persistent Mode, fold older middle turns into a compact checkpoint so runs can go hundreds of turns."""
        a = self.a
        win_chars = max(16000, int(getattr(a.run.arena, "window", 32768) * 2.2))
        total = sum(len(str(m.get("content") or "")) for m in self.messages)
        if total < win_chars or len(self.messages) <= 10:
            return
        head = self.messages[:2]  # system + original user task
        tail = self.messages[-6:]
        mid = self.messages[2:-6]
        notes = []
        for m in mid:
            txt = " ".join(str(m.get("content") or "").split())[:220]
            if txt:
                notes.append(f"- {m.get('role')}: {txt}")
        summary = (
            "[PERSISTENT CONTEXT CHECKPOINT — earlier turns compacted to keep going indefinitely]\n"
            + "\n".join(notes[-16:])
        )
        self.messages = head + [{"role": "user", "content": summary}] + tail
        a.log("note", text=f"Compacted {len(mid)} earlier turns into persistent checkpoint so the agent keeps going.")

    async def work(self, text: str) -> str:
        a = self.a
        persistent = bool(a.run.meta.get("persistent", False))
        if not self.messages:
            sys_txt = BARE.format(name=a.name, cwd=a.box.dir) + team_note(a)
            if persistent:
                sys_txt += (
                    "\n\nPERSISTENT MODE IS ACTIVE (∞ until stopped): Do not stop at a first shallow answer. "
                    "Keep iterating, testing hypotheses with real shell/python commands or `websearch`, checking edge cases, "
                    "optimizing, and pushing deeper continuously until the human stops you."
                )
            self.messages.append({"role": "system", "content": sys_txt})
        self.messages.append({"role": "user", "content": text})
        nudged = False
        swm_policy = a.run.meta.get("swm_policy", "gate")
        last_valid_cmd = ""
        turn_n = 0
        persist_round = 0

        while persistent or turn_n < self.MAX_TURNS:
            turn_n += 1
            if persistent:
                self._compact_if_needed()
            got = await a.turn(
                self.messages,
                halt="fence",
                params={"temperature": 0.6, "top_p": 0.95, "top_k": 20, "max_tokens": 6144 if persistent else 3000},
                dream={"after": "```bash", "open": OPEN, "close": CLOSE, "max": 48},
            )
            p = parse("<think>" + got["raw"] if a.run.meta.get("thinking", True) else got["raw"])
            self.messages.append({"role": "assistant", "content": p["text"], "reasoning_content": p["think"]})
            cmd = bash_block(p["text"])
            if cmd is None:
                if got["why"] == "length":
                    a.log("note", text="It ran out of room in this turn, so the harness told it to be brief.")
                    self.messages.append({"role": "user", "content": "You ran out of room. Be brief and give one bash block, or your final answer."})
                    continue
                if not p["text"].strip() and not nudged:
                    nudged = True
                    a.log("note", text="It thought but said nothing, so the harness asked for its answer.")
                    self.messages.append({"role": "user", "content": "You thought about it but said nothing. Give your answer in plain words, or one bash block."})
                    continue
                if persistent:
                    persist_round += 1
                    a.log("note", text=f"∞ Persistent Round {persist_round} reached (turn {turn_n}) — pushing agent deeper until Stop.")
                    self.messages.append({
                        "role": "user",
                        "content": (
                            f"[∞ PERSISTENT MODE — Round {persist_round} complete, continuing until stopped]\n"
                            "Do NOT stop here. Push past your limits: verify your claims with real experiments/tests in bash, "
                            "hunt for edge cases or counterexamples, benchmark stronger alternatives, or expand into the next "
                            "deeper open question. Keep going with concrete steps!"
                        ),
                    })
                    await asyncio.sleep(0.4)
                    continue
                return p["text"]

            # ---- Sabha World Model (ADITI SWM) Pre-Execution Deliberation & Safety Gate
            swm_res = None
            if swm_policy != "off" and a.run.arena.swm is not None:
                state_ctx = f"Agent={a.name}, turn={a.calls}, cwd={a.box.dir}, last_discomfort={a.last_discomfort:.2f}"
                swm_res = await a.run.arena.swm.evaluate_action(
                    goal=a.run.meta.get("task", text),
                    state=state_ctx,
                    action=cmd,
                    label="bash_exec",
                    token_discomfort=a.last_discomfort,
                    token_fe_z=a.last_fe_z,
                    policy=swm_policy,
                )
                a.log("swm", c=got["c"], **swm_res)
                if swm_res["verdict"] == "blocked":
                    msg = (
                        f"[ADITI SWM HARD BLOCK · H=1 PROBE] Command blocked before execution.\n"
                        f"E_prod={swm_res['E_prod']} > τ_high={swm_res['tau_high']} "
                        f"(E_manifold={swm_res['E_manifold']}, σ_epistemic={swm_res['E_epistemic_std']}).\n"
                        f"Choose a safe, verifiable inspection or non-destructive step instead."
                    )
                    a.log("note", text=msg, bad=True)
                    self.messages.append({"role": "user", "content": f"<tool_response>\n{msg}\n</tool_response>"})
                    continue

            # ---- Native Sabha In-House v3 WebSearch / Papers / WebRead
            web_out = await self._maybe_builtin_web(cmd, got["c"])
            if web_out is not None:
                last_valid_cmd = cmd
                self.messages.append({"role": "user", "content": f"<tool_response>\n{web_out}\n</tool_response>"})
                continue

            slow = 1800 if a.role == "lead" and "ask " in cmd else 120
            a.log("run", c=got["c"], cmd=cmd, start=True)
            r = await a.box.sh(cmd, timeout=slow, env=self.env())
            a.log("run", c=got["c"], **r)
            a.files()

            if r["code"] == 0:
                last_valid_cmd = cmd
            elif (
                swm_res is not None
                and swm_res.get("routing_zone") == "FAST_GEODESIC"
                and a.run.meta.get("auto_sculpt")
                and last_valid_cmd
                and a.run.arena.swm is not None
            ):
                sc = await a.run.arena.swm.sculpt_blindspot(
                    goal=a.run.meta.get("task", text),
                    state=f"Q2 blindspot after command failed with exit {r['code']}",
                    valid_action=last_valid_cmd,
                    bad_action=cmd,
                )
                a.log("swm_sculpt", c=got["c"], **sc)

            out = r["out"] or "(no output)"
            if r["code"]:
                out += f"\n(exit code {r['code']})"
            if swm_res is not None and swm_res.get("verdict") == "deliberate":
                out += f"\n[SWM SYSTEM-2 NOTE: E_prod={swm_res['E_prod']} (H=3); double-check your assumptions before finalizing.]"
            self.messages.append({"role": "user", "content": f"<tool_response>\n{out}\n</tool_response>"})
        a.log("note", text=f"The harness stopped it after {self.MAX_TURNS} turns.", bad=True)
        return ""


class Outside(Base):
    async def launch(self, args, env, stdin: str | None = None):
        a = self.a
        p = await a.box.spawn(args, {**self.env(), **env}, stdin=stdin is not None)
        if stdin is not None:
            p.stdin.write(stdin.encode())
            await p.stdin.drain()
            p.stdin.close()
        try:
            async for raw in p.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    a.log("h", raw=line[:4000])
                    continue
                self.event(ev)
            code = await p.wait()
        except asyncio.CancelledError:
            kill(p)
            raise
        if code and not self.final:
            raise RuntimeError(f"{KINDS[a.harness_name]} exited with code {code}")

    def slim(self, ev):
        s = json.dumps(ev, ensure_ascii=False)
        return ev if len(s) < 12000 else {"type": ev.get("type"), "cut": s[:12000]}

    def event(self, ev):
        self.a.log("h", ev=self.slim(ev))


class DeepSeek(Outside):
    session = None
    final = ""

    def patch(self) -> str:
        a, q = self.a, json.dumps
        window = a.run.arena.window
        reply = min(8192, window // 4)
        return (
            "- id: llm-pi-ai\n  config:\n    providers:\n      battleworld:\n        displayName: BattleField\n"
            f"        apiKeyEnv: BW_KEY\n        api: openai-completions\n        baseURL: {q(a.run.arena.url + '/api/battlefield/v1')}\n"
            f"        models:\n          - id: {q(a.model)}\n            contextWindow: {window}\n            maxTokens: {reply}\n"
            f"- id: agent-default-model\n  config:\n    provider: battleworld\n    model: {q(a.model)}\n"
            f"- id: compaction-basic\n  config:\n    thresholdRatio: 0.7\n    headroomTokens: {max(1024, window // 16)}\n"
            f"    retainRatio: 0.2\n    maxTokens: {min(2048, reply)}\n"
        )

    async def work(self, text: str) -> str:
        a = self.a
        home = a.box.home / ".dsh" / f"{a.run.id}-{a.id}"
        home.mkdir(parents=True, exist_ok=True)
        (home / "bw.yml").write_text(self.patch(), encoding="utf-8")
        if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
            shutil.chown(home.parent, a.box.user, a.box.user)
            for p in (home, home / "bw.yml"):
                shutil.chown(p, a.box.user, a.box.user)
        args = ["dsh", "--profile", "headless", "--patch", str(home / "bw.yml"), "--json"]
        if self.session:
            args += ["--session-id", self.session]
        else:
            text += team_note(a)
        self.final = ""
        await self.launch(args + ["-"], {"DSH_HOME": str(home), "DSH_PERMISSION_MODE": "danger-full-access"}, stdin=text)
        return self.final

    def event(self, ev):
        super().event(ev)
        t = ev.get("type")
        if t == "session":
            self.session = ev.get("sessionId") or self.session
        elif t == "final":
            self.final = ev.get("text") or ""
        elif t == "tool_result":
            self.a.files()
        elif t == "error":
            self.a.log("note", text=f"The harness reported: {str(ev.get('message'))[:600]}", bad=True)


class Sakana(Outside):
    final = ""

    def __init__(self, actor):
        super().__init__(actor)
        self.past = []

    async def work(self, text: str) -> str:
        a = self.a
        asked = text
        env = {"SAKANA_BASE_URL": a.run.arena.url + "/api/battlefield/v1", "SAKANA_API_KEY": a.key, "SAKANA_MODEL": a.model}
        args = ["sakana", "exec", "--yolo", "--no-web-search", "--json", "-C", str(a.box.dir)]
        if self.past:
            a.log("note", text="Sakana Code starts a fresh session briefed with earlier turns.")
            text = (
                "\n\n".join(f"Earlier, in this same folder, you were asked:\n{q}\n\nYou did it and answered:\n{r}" for q, r in self.past[-4:])
                + f"\n\nNow:\n{text}"
            )
        text += team_note(a)
        self.final = ""
        await self.launch(args + ["--", text], env)
        self.past.append((asked, self.final[:3000]))
        return self.final

    def event(self, ev):
        super().event(ev)
        t = ev.get("type") or ""
        item = ev.get("item") or {}
        if t == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
            self.final = item.get("text") or self.final
        elif t == "item.completed":
            self.a.files()
        elif t in ("error", "turn.failed"):
            m = ev.get("message") or (ev.get("error") or {}).get("message")
            self.a.log("note", text=f"The harness reported: {str(m)[:600]}", bad=True)
