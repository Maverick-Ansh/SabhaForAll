"""Unit & E2E verification for Ira v2 (20x Personal Chief-of-Staff):
  - Memory v2: Open Loops / Commitments CRUD + overdue detection, Personal Playbooks CRUD,
    rules.md learned corrections, hybrid TF-IDF search_memory
  - Ira Tool Engine (sabha/ira_tools.py): 22 native tools, Cross-Sabha omniscience
    (search_codex, list_codex_ideas, search_studies), web_scout, start_watch,
    memory_upsert, commitment_add/done, inline <tool_call> parser
  - Proactive Chief-of-Staff Pulse + Dismiss + Playbook Run + Commitments REST API
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sabha.ira_memory import IraMemory
from sabha.ira_tools import ALL_IRA_TOOLS, _extract_inline_tool_calls, execute_ira_tool

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"PASS {name}")
    else:
        FAILS.append(name)
        print(f"FAIL {name}: {detail}")


def req(base: str, method: str, path: str, body=None, expect_err: bool = False):
    data = None if body is None else json.dumps(body).encode("utf-8")
    r = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if expect_err:
            return {"_status": e.code, "_body": e.read().decode("utf-8", errors="replace")}
        raise


def unit_tests() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sabha-ira-v2-unit-"))
    mem = IraMemory(tmp)

    # 1) rules.md exists by default + hybrid TF-IDF search
    files = {f["name"] for f in mem.list_files()}
    check("memory v2: rules.md created by default", "rules.md" in files, str(files))
    mem.add_line("rules.md", "Always quote India prices in INR from Amazon.in or Flipkart")
    mem.add_line("people.md", "Rahul Mehta — product lead on world models")
    hits = mem.search_memory("INR Amazon prices")
    check("memory v2: hybrid TF-IDF search finds rules.md entry",
          len(hits) >= 1 and hits[0]["source"] == "rules.md", str(hits))

    # 2) Commitments / Open Loops CRUD & overdue detection
    c1 = mem.add_commitment("Send architecture PDF to Rahul", owner="me", counterparty="Rahul",
                            due_ts=time.time() - 3600, due_text="1 hour ago")
    c2 = mem.add_commitment("Waiting for GPU quota approval", owner="other", counterparty="Kaggle",
                            due_ts=time.time() + 7200, due_text="in 2 hours")
    check("commitments: created 2 open loops", len(mem.list_commitments("open")) == 2)
    od = mem.overdue_commitments(horizon_s=86400)
    check("commitments: detects overdue and due-soon loops",
          len(od) == 2 and od[0]["id"] == c1["id"] and od[0]["overdue"] is True, str(od))
    mem.complete_commitment(c1["id"])
    check("commitments: complete moves loop out of open list",
          len(mem.list_commitments("open")) == 1 and len(mem.list_commitments("done")) == 1)
    mem.delete_commitment(c2["id"])
    check("commitments: delete removes loop", len(mem.list_commitments("all")) == 1)

    # 3) Playbooks built-in + custom CRUD
    pbs = mem.list_playbooks()
    check("playbooks: 5 built-in playbooks loaded", len(pbs) >= 5, str(len(pbs)))
    custom = mem.save_playbook({"name": "Friday Ship Review", "prompt": "List my SabhaForAll ideas and open loops."})
    check("playbooks: custom playbook saved", any(p["id"] == custom["id"] for p in mem.list_playbooks()))
    mem.delete_playbook(custom["id"])
    check("playbooks: custom playbook deleted", not any(p["id"] == custom["id"] for p in mem.list_playbooks()))

    # 4) Tool registry & inline <tool_call> parser
    tool_names = {t["function"]["name"] for t in ALL_IRA_TOOLS}
    needed = {"check_email", "send_email", "agenda", "add_event", "web_scout", "start_watch",
              "search_codex", "list_codex_ideas", "search_studies", "memory_upsert", "commitment_add", "schedule_task"}
    check("ira_tools: unified registry exposes 20+ native tools",
          len(tool_names) >= 20 and needed.issubset(tool_names), f"missing={needed - tool_names}")
    cleaned, parsed_calls = _extract_inline_tool_calls(
        'Checking now <tool_call>{"name": "search_codex", "arguments": {"query": "ira"}}</tool_call>'
    )
    check("ira_tools: parses inline <tool_call> fallback",
          cleaned == "Checking now" and len(parsed_calls) == 1 and parsed_calls[0]["name"] == "search_codex")

    # 5) Execute Cross-Sabha Omniscience + Memory tools directly
    fake_codex = SimpleNamespace(
        jobs={
            "cx_demo": {
                "id": "cx_demo",
                "title": "Maverick-Ansh/SabhaForAll",
                "notes": [{"file": "sabha/ira.py", "line_start": 1400, "kind": "idea", "text": "Add ReAct tool loop to Ira"}],
                "blocks": [{"file": "sabha/ira.py", "start_line": 1399, "end_line": 1515, "title": "IraManager.talk", "summary": "Main chat handler"}],
                "files": [{"path": "sabha/ira.py", "lines_total": 3000}],
            }
        },
        list=lambda: {"jobs": []},
    )
    fake_study = SimpleNamespace(
        list=lambda: [{"id": "st_1", "title": "JEPA World Models", "status": "done"}],
        studies={"st_1": {"guides": {"atlas": {"text": "Predictive latent architecture for video planning."}}}},
    )
    fake_hub = SimpleNamespace(codex=fake_codex, study=fake_study, personal=None, web_research=None)
    fake_ira = SimpleNamespace(hub=fake_hub, memory=mem, owner_tz=lambda: "Asia/Kolkata", backup_soon=lambda: None)

    async def _run_tools():
        out_cx, tr_cx = await execute_ira_tool(fake_ira, "search_codex", {"query": "ReAct"})
        check("tool search_codex: finds inline Code Idea & block", "Add ReAct tool loop" in out_cx and tr_cx["ok"], out_cx)
        out_id, tr_id = await execute_ira_tool(fake_ira, "list_codex_ideas", {})
        check("tool list_codex_ideas: returns user's inline ideas", "sabha/ira.py:1400" in out_id and tr_id["ok"], out_id)
        out_st, tr_st = await execute_ira_tool(fake_ira, "search_studies", {"query": "JEPA"})
        check("tool search_studies: finds paper & Atlas guide", "Predictive latent" in out_st and tr_st["ok"], out_st)
        out_m, tr_m = await execute_ira_tool(fake_ira, "memory_upsert", {"file": "rules.md", "line": "Keep voice replies under 30s"})
        check("tool memory_upsert: edits rules.md live", tr_m["ok"] and "under 30s" in mem.view("rules.md"), out_m)
        out_cm, tr_cm = await execute_ira_tool(fake_ira, "commitment_add", {"title": "Review PR #42", "owner": "me", "due_text": "tomorrow 10:00"})
        check("tool commitment_add: tracks open loop", tr_cm["ok"] and "Review PR #42" in out_cm, out_cm)

    asyncio.run(_run_tools())


def e2e_hub_tests() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tempfile.mkdtemp(prefix="sabha-ira-v2-e2e-")
    hub = subprocess.Popen(
        [sys.executable, "-m", "sabha", "--demo", "--no-auth", "--port", str(port), "--data", data],
        cwd=os.path.join(os.path.dirname(__file__), ".."),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/api/ira", timeout=2)
                break
            except Exception:
                time.sleep(0.4)

        # 1) Snapshot includes commitments, playbooks, proactive
        st = req(base, "GET", "/api/ira")
        check("e2e /api/ira: exposes commitments, playbooks & proactive",
              isinstance(st.get("commitments"), list) and len(st.get("playbooks") or []) >= 5 and isinstance(st.get("proactive"), list))

        # 2) Commitments REST CRUD + Proactive Pulse triggers overdue loop card
        cm = req(base, "POST", "/api/ira/commitments", {
            "title": "Send Sabha demo link to friend",
            "owner": "me",
            "counterparty": "Friend",
            "due_ts": time.time() - 120,
            "due_text": "2m ago",
        })
        check("e2e POST /api/ira/commitments: creates loop", cm.get("id", "").startswith("cm_"))

        pulse = req(base, "POST", "/api/ira/proactive/run", {})
        cards = pulse.get("cards") or []
        check("e2e POST /api/ira/proactive/run: generates overdue commitment card",
              any(c.get("kind") == "commitment" and "Send Sabha demo link" in (c.get("body") or "") for c in cards),
              str(cards))

        # Dismiss the proactive card
        pr_id = next(c["id"] for c in cards if c.get("kind") == "commitment")
        req(base, "POST", f"/api/ira/proactive/{pr_id}/dismiss", {})
        after_pr = req(base, "GET", "/api/ira/proactive")["cards"]
        check("e2e dismiss proactive card removes it from active list",
              not any(c["id"] == pr_id for c in after_pr))

        # Complete & delete commitment
        done_cm = req(base, "PATCH", f"/api/ira/commitments/{cm['id']}", {"status": "done"})
        check("e2e PATCH commitment marks done", done_cm.get("status") == "done")
        req(base, "DELETE", f"/api/ira/commitments/{cm['id']}")
        rem = req(base, "GET", "/api/ira/commitments?status=all")["commitments"]
        check("e2e DELETE commitment removes it", not any(c["id"] == cm["id"] for c in rem))

        # 3) Custom Playbook CRUD + Run Playbook
        pb = req(base, "POST", "/api/ira/playbooks", {"name": "Quick Check", "prompt": "What are my open commitments?"})
        run_pb = req(base, "POST", f"/api/ira/playbooks/{pb['id']}/run", {})
        check("e2e playbook run returns message & tool_trace",
              run_pb.get("ok") is True and isinstance(run_pb.get("tool_trace"), list) and bool((run_pb.get("message") or {}).get("text")))
        req(base, "DELETE", f"/api/ira/playbooks/{pb['id']}")
        err_builtin = req(base, "DELETE", "/api/ira/playbooks/pb_morning_ceo", expect_err=True)
        check("e2e built-in playbook protected from delete (400)", err_builtin.get("_status") == 400, str(err_builtin))

        # 4) Chat returns tool_trace & approvals
        chat = req(base, "POST", "/api/ira/chat", {"text": "Remember that I prefer INR prices"})
        check("e2e /api/ira/chat returns message, tool_trace & approvals",
              chat.get("ok") is True and isinstance(chat.get("tool_trace"), list) and isinstance(chat.get("approvals"), list))
    finally:
        hub.terminate()
        try:
            hub.wait(10)
        except Exception:
            hub.kill()


def main() -> int:
    unit_tests()
    e2e_hub_tests()
    print("ALL IRA V2 TESTS PASSED" if not FAILS else f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
