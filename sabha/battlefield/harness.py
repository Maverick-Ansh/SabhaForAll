"""BattleField Harnesses with native Sabha World Model (ADITI SWM) Gating.

    bare      transparent single-page harness with SWM energy gating + Q2 blindspot tracking
    deepseek  DeepSeek Harness (`dsh`), unmodified, routed through BattleField wire proxy
    sakana    Sakana Code (`sakana`), unmodified, routed through BattleField wire proxy
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil

from .box import kill
from .wire import bash_block, parse

KINDS = {
    "bare": "Bare (SWM-Gated)",
    "deepseek": "DeepSeek Harness",
    "sakana": "Sakana Code",
}

OPEN = "<|im_end|>\n<|im_start|>user\n<tool_response>\n"
CLOSE = "</tool_response>"

BARE = """You are {name}. You can talk, and you have a shell in the folder {cwd}.

If a message only needs an answer, answer in plain words straight away. Nothing has to be run.

If it needs something done, write one bash block:

```bash
the command
```

It runs at once and you get back what it printed. One block per turn. Every block starts in the same folder; files stay, shell variables do not. To write a file, use cat with a quoted heredoc.

Look before you change things, and test what you made. When the task is finished, answer in plain words without a bash block."""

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
    """Transparent SWM-gated harness: ask model -> score with ADITI SWM -> run -> track Q2 blindspots."""

    MAX_TURNS = 40

    def __init__(self, actor):
        super().__init__(actor)
        self.messages: list[dict] = []

    async def work(self, text: str) -> str:
        a = self.a
        if not self.messages:
            self.messages.append({"role": "system", "content": BARE.format(name=a.name, cwd=a.box.dir) + team_note(a)})
        self.messages.append({"role": "user", "content": text})
        nudged = False
        swm_policy = a.run.meta.get("swm_policy", "gate")
        last_valid_cmd = ""

        for _ in range(self.MAX_TURNS):
            got = await a.turn(
                self.messages,
                halt="fence",
                params={"temperature": 0.6, "top_p": 0.95, "top_k": 20, "max_tokens": 3000},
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

            slow = 1800 if a.role == "lead" and "ask " in cmd else 120
            a.log("run", c=got["c"], cmd=cmd, start=True)
            r = await a.box.sh(cmd, timeout=slow, env=self.env())
            a.log("run", c=got["c"], **r)
            a.files()

            # ---- Q2 Blindspot Detection + Auto-Sculpt option (when FAST_GEODESIC failed!)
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
