"""End-to-end tests for Codex inline ideas & frontier export, explanation removal,
full codebase deletion (local + cloud), and Study paper saving/exporting/cloud sync.

Run: python tests/test_codex_study_upgrades.py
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sabha.codex import CodexManager  # noqa: E402
from sabha.codex_repo import classify  # noqa: E402
from sabha.study import StudyManager  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def req(base: str, method: str, path: str, body=None, raw: bool = False):
    r = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    with urllib.request.urlopen(r, timeout=60) as resp:
        data = resp.read()
        return data.decode("utf-8") if raw else json.loads(data or b"{}")


def unit_cloud_delete_and_classify() -> None:
    # 1) Extended code file classification
    check("classify: .tf is source", classify("infra/main.tf", 500)["kind"] == "source")
    check("classify: .nix is source", classify("flake.nix", 500)["kind"] == "source")
    check("classify: .tex is docs", classify("paper/main.tex", 500)["kind"] == "docs")
    check("classify: .graphql is source", classify("api/schema.graphql", 500)["kind"] == "source")

    # 2) Cloud deletion never resurrects a deleted Codex job or Study paper
    tmp = Path(tempfile.mkdtemp(prefix="sabha-cloud-del-"))
    deleted_calls: list[tuple[list[str], dict, str]] = []
    mirrored_calls: list[tuple[dict, str]] = []

    class FakeSync:
        def token(self):
            return "hf_fake"

        def status(self):
            return {"linked": True, "repo": "me/sabha-drive", "has_token": True, "error": ""}

        def mirror_later(self, items, msg):
            mirrored_calls.append((items, msg))

        def delete_paths_later(self, paths, extra_adds=None, message=""):
            deleted_calls.append((paths, extra_adds or {}, message))

    class FakeBus:
        def emit(self, *a, **k):
            pass

    hub = SimpleNamespace(
        cfg=SimpleNamespace(data_dir=tmp, demo=False),
        drive=SimpleNamespace(sync=FakeSync()),
        bus=FakeBus(),
        store=SimpleNamespace(models={}),
        settings=SimpleNamespace(get=lambda k, d="": d),
    )

    cm = CodexManager(hub)
    # Seed one local + cloud job and one cloud-only job
    cm.jobs["cx_localcloud"] = {"id": "cx_localcloud", "title": "Repo A", "status": "done", "created": 100, "doc": {"cells": [], "stats": {}}}
    cm._remote["cx_localcloud"] = {"id": "cx_localcloud", "title": "Repo A", "created": 100}
    cm._remote["cx_cloudonly"] = {"id": "cx_cloudonly", "title": "Repo B", "created": 200}

    asyncio.run(cm.delete("cx_localcloud"))
    ids_after_1 = {j["id"] for j in cm.list()["jobs"]}
    check("codex delete: removes local+cloud job from list (no zombie)", "cx_localcloud" not in ids_after_1, str(ids_after_1))
    check("codex delete: invokes cloud path deletion + index update",
          any("codex/cx_localcloud/artifact.json" in c[0] and "codex/index.json" in c[1] for c in deleted_calls))

    asyncio.run(cm.delete("cx_cloudonly"))
    ids_after_2 = {j["id"] for j in cm.list()["jobs"]}
    check("codex delete: deletes cloud-only job without 404", "cx_cloudonly" not in ids_after_2, str(ids_after_2))

    # Study cloud save + delete
    sm = StudyManager(hub)
    st = {
        "id": "st_saved1",
        "title": "Attention Is All You Need",
        "status": "ready",
        "created_ts": 500,
        "paper": {"title": "Attention Is All You Need", "authors": ["Vaswani"], "abstract": "Transformers.", "n_words": 100, "n_paras": 1},
        "guides": {
            "atlas": {"state": "done", "tour": [{"kind": "text", "title": "Overview", "say": "Self-attention replaces recurrence."}], "extra": {}},
            "vernier": {"state": "done", "tour": [], "extra": {}},
            "lantern": {"state": "ready", "tour": [], "extra": {"explained": 1}},
            "horizon": {"state": "done", "tour": [], "extra": {}},
        },
    }
    sm.studies[st["id"]] = st
    d = sm._dir(st["id"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "paper.json").write_text(json.dumps({"sections": [{"title": "Intro", "first": 0}], "paras": [{"i": 0, "sec": 0, "kind": "p", "text": "Self-attention works well."}]}), "utf-8")
    sm._explains[st["id"]] = {"0": "**In plain words** Attention connects tokens directly."}
    res = sm.save_now(st["id"])
    check("study save_now: mirrors to HF cloud", res["ok"] and res["in_cloud"] and any("studies/index.json" in m[0] for m in mirrored_calls))
    md = sm.render_markdown(st["id"])
    check("study export.md: contains title, Atlas & Lantern notes",
          "Attention Is All You Need" in md and "Self-attention replaces recurrence." in md and "Attention connects tokens directly." in md)
    html = sm.render_html(st["id"])
    check("study export.html: standalone HTML rendered", "<!doctype html>" in html.lower() and "Attention Is All You Need" in html)

    asyncio.run(sm.delete(st["id"]))
    check("study delete: removes from local & cloud list", not any(x["id"] == st["id"] for x in sm.list()))
    check("study delete: deletes cloud study files",
          any("studies/st_saved1/study.json" in c[0] and "studies/index.json" in c[1] for c in deleted_calls))


def live_hub_e2e() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tempfile.mkdtemp(prefix="sabha-e2e-upgrades-")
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
                urllib.request.urlopen(base + "/api/codex", timeout=2)
                break
            except Exception:
                time.sleep(0.4)

        # 1) Create a Codex analysis with pasted code
        sample_code = "\n".join([
            "import math",
            "",
            "def attention(q, k, v):",
            "    scale = math.sqrt(len(q))",
            "    scores = [sum(a * b for a, b in zip(q, k)) / scale]",
            "    return scores[0] * v[0]",
            "",
            "def run():",
            "    return attention([1.0, 2.0], [3.0, 4.0], [5.0])",
        ])
        created = req(base, "POST", "/api/codex", {"code": sample_code, "title": "mini_attn.py"})
        cid = created["id"]
        art = None
        for _ in range(40):
            art = req(base, "GET", f"/api/codex/{cid}")
            if art["status"] in ("done", "failed"):
                break
            time.sleep(0.4)
        check("codex e2e: analysis completes", art and art["status"] == "done", str(art.get("status")))
        check("codex e2e: line explanations created", len(art["line_explanations"]) >= 5)

        # 2) Write inline ideas on a line, a block, and codebase-wide
        first_blk = art["blocks"][0]
        n1 = req(base, "POST", f"/api/codex/{cid}/notes", {
            "scope": "line",
            "kind": "change",
            "file": art["doc"]["cells"][0]["label"],
            "line_start": 4,
            "line_end": 4,
            "global_line": 4,
            "block_id": first_blk["id"],
            "text": "Replace math.sqrt(len(q)) with cached inv_sqrt_d for speed.",
        })
        check("ideas: line idea saved with anchored code snippet",
              n1["id"].startswith("nt_") and ">>>" in n1["code_snippet"] and "scale = math.sqrt" in n1["code_snippet"],
              repr(n1.get("code_snippet")))

        n2 = req(base, "POST", f"/api/codex/{cid}/notes", {
            "scope": "block",
            "kind": "idea",
            "block_id": first_blk["id"],
            "text": "Add FlashAttention-style tiling here.",
        })
        check("ideas: block idea saved", n2["block_id"] == first_blk["id"] and n2["kind"] == "idea")

        # Update note
        upd = req(base, "PATCH", f"/api/codex/{cid}/notes/{n2['id']}", {"text": "Add FlashAttention-2 tiling here.", "kind": "change"})
        check("ideas: update note persists", upd["text"] == "Add FlashAttention-2 tiling here." and upd["kind"] == "change")

        # Export Frontier Marked Doc
        md = req(base, "GET", f"/api/codex/{cid}/ideas.md", raw=True)
        check("ideas.md: contains marked spec header, both notes, code anchor & instructions",
              "mini_attn.py" in md
              and "[CHANGE]" in md
              and "inv_sqrt_d" in md
              and "FlashAttention-2" in md
              and ">>>" in md
              and "Instructions for Frontier Coding Model" in md)

        # Delete one note
        req(base, "DELETE", f"/api/codex/{cid}/notes/{n2['id']}")
        notes_now = req(base, "GET", f"/api/codex/{cid}/notes")["notes"]
        check("ideas: delete note removes only that note", len(notes_now) == 1 and notes_now[0]["id"] == n1["id"])

        # 2b) Agent Navigator (direct view, direct line, semantic search) & Floating Idea Scribe
        nav_see = req(base, "POST", f"/api/codex/{cid}/navigate", {"q": "open see everything"})
        check("navigate: direct sub-view switch", nav_see.get("action", {}).get("sub_view") == "see")
        nav_line = req(base, "POST", f"/api/codex/{cid}/navigate", {"q": "take me to line 4", "current_file": art["doc"]["cells"][0]["label"]})
        check("navigate: direct line jump", nav_line.get("action", {}).get("line") == 4 and nav_line.get("action", {}).get("global_line") == 4)
        nav_sem = req(base, "POST", f"/api/codex/{cid}/navigate", {"q": "where is attention scale computed?"})
        check("navigate: semantic jump returns action + hits",
              bool(nav_sem.get("action")) and len(nav_sem.get("hits") or []) >= 1 and nav_sem["action"].get("block_id") == first_blk["id"])
        assist = req(base, "POST", f"/api/codex/{cid}/idea-assist", {
            "raw": "We should fix the bug when q is empty so sqrt doesn't divide by zero",
            "file": art["doc"]["cells"][0]["label"],
            "line_start": 4,
            "global_line": 4,
            "block_id": first_blk["id"],
        })
        check("idea-assist: classifies bug and saves anchored note",
              assist.get("note", {}).get("kind") == "bug" and assist.get("total_notes") == 2 and bool(assist.get("assistant_reply")))

        # 3) Remove code explanations
        clr = req(base, "POST", f"/api/codex/{cid}/explanations/clear", {})
        art_clr = req(base, "GET", f"/api/codex/{cid}")
        check("explanations: clear removes all line explanations",
              clr["removed"] >= 5 and len(art_clr["line_explanations"]) == 0 and art_clr["agents"]["line_explainer"]["status"] == "off")

        # 4) Delete codebase completely
        req(base, "DELETE", f"/api/codex/{cid}")
        jobs_after = req(base, "GET", "/api/codex")["jobs"]
        check("codex delete e2e: removed from list", not any(j["id"] == cid for j in jobs_after))
        try:
            req(base, "GET", f"/api/codex/{cid}")
            check("codex delete e2e: GET returns 404", False)
        except urllib.error.HTTPError as e:
            check("codex delete e2e: GET returns 404", e.code == 404)

        # 5) Study save & export e2e
        paper_txt = """## 1 Introduction

Large language models read long documents slowly. We propose SparseRoute, a reader that skips redundant blocks while preserving full accuracy across benchmarks.

On ImageNet-1K and LongBench, SparseRoute reaches 92.4% accuracy, compared with 89.1% for the dense baseline, while using 2.8x fewer FLOPs.

## 2 Method

Each block of 64 tokens receives a routing gate score from a lightweight MLP over 8 experts per layer. Tokens below 0.25 bypass heavy attention heads.

## 3 Results

SparseRoute runs 2.3 times faster than the dense baseline on a single T4 GPU at batch size 8.
"""
        st = req(base, "POST", "/api/studies", {"text": paper_txt, "question": "How does routing work?"})
        sid = st["id"]
        for _ in range(40):
            st = req(base, "GET", f"/api/studies/{sid}")
            if st["status"] == "failed" or (st["status"] == "ready" and all(g["state"] not in ("working", "waiting") for g in st["guides"].values())):
                break
            time.sleep(0.4)
        check("study e2e: guides finished", st["status"] == "ready", st.get("error", ""))
        req(base, "POST", f"/api/studies/{sid}/explain", {"i": 0})
        paper_res = req(base, "GET", f"/api/studies/{sid}/paper")
        check("study e2e: /paper returns cached Lantern explains", "0" in (paper_res.get("explains") or {}))
        sv = req(base, "POST", f"/api/studies/{sid}/save")
        check("study e2e: POST /save succeeds", sv.get("ok") is True and sv.get("saved_local") is True)
        smd = req(base, "GET", f"/api/studies/{sid}/export.md", raw=True)
        shtml = req(base, "GET", f"/api/studies/{sid}/export.html", raw=True)
        check("study e2e: export.md has Lantern & Atlas", "Lantern" in smd and "Atlas" in smd)
        check("study e2e: export.html is valid HTML", "<!doctype html>" in shtml.lower())
        arch = req(base, "GET", "/api/archive")
        check("archive e2e: includes saved studies", any(x["id"] == sid for x in (arch.get("studies") or [])))
    finally:
        hub.terminate()
        try:
            hub.wait(10)
        except Exception:
            hub.kill()


def main() -> int:
    unit_cloud_delete_and_classify()
    live_hub_e2e()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
