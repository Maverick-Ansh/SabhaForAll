"""Tests for Codex AI Doubt context builder & ask_doubt endpoint, plus inline composer regression guards."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sabha.codex import CodexManager  # noqa: E402


def _make_manager(tmp: Path) -> CodexManager:
    hub = SimpleNamespace(
        cfg=SimpleNamespace(data_dir=tmp, demo=True),
        drive=None,
        bus=SimpleNamespace(emit=lambda *a, **k: None),
        store=SimpleNamespace(models={}),
        settings=SimpleNamespace(get=lambda k, d="": d),
    )
    return CodexManager(hub)


def _seed_job(cm: CodexManager) -> str:
    cid = "cx_doubt_test"
    cm.jobs[cid] = {
        "id": cid,
        "title": "SIVA Core Architecture",
        "status": "done",
        "created": 100,
        "updated": 100,
        "architecture": {
            "headline": "Neuro-symbolic world model",
            "summary": "Combines a RepoSymbolicGraph with a Code-JEPA predictor.",
        },
        "doc": {
            "source_type": "ipynb",
            "stats": {"cells": 1, "code_lines": 5},
            "cells": [
                {
                    "index": 3,
                    "label": "Cell 03 [In 4]",
                    "title": "siva/env_repo.py",
                    "lang": "python",
                    "start_line": 677,
                    "end_line": 681,
                    "page_start": 4,
                    "lines": [
                        {"n": 677, "text": "def __init__(self, repo_dir: str):"},
                        {"n": 678, "text": "    self.repo_dir = Path(repo_dir).resolve()"},
                        {"n": 679, "text": "    self.module_graph = nx.DiGraph()"},
                    ],
                    "output": "Graph initialized: 12 nodes",
                }
            ],
        },
        "blocks": [
            {
                "id": "B22",
                "title": "RepoSymbolicGraph Init",
                "cell_index": 3,
                "cell_label": "Cell 03 [In 4]",
                "start_line": 677,
                "end_line": 679,
                "hue": "lilac",
                "core_purpose": "Initializes directory paths and empty directed module graph.",
                "codebase_role": "Entry point for repo indexing.",
                "inputs": ["repo_dir"],
                "outputs": ["self.module_graph"],
                "multiblock_id": "MB02",
                "upstream": [],
                "downstream": [{"id": "B23", "title": "Parse AST", "kind": "feeds", "why": "populates graph"}],
            }
        ],
        "multiblocks": [
            {
                "id": "MB02",
                "title": "Training & Optimization Pipeline",
                "hue": "lilac",
                "block_ids": ["B22"],
                "core_purpose": "Builds symbolic repo graph and trains JEPA.",
            }
        ],
        "relations": [],
        "line_explanations": {
            "679": {"short": "Init directed graph", "detail": "Creates a NetworkX DiGraph for module dependencies.", "role": "setup"}
        },
        "notes": [
            {"id": "n1", "scope": "block", "kind": "idea", "block_id": "B22", "file": "", "text": "Use Tree-sitter instead of ast"}
        ],
        "seen": {"blocks": [], "cells": [], "files": []},
    }
    return cid


def test_doubt_context_and_ask_demo() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sabha-doubt-"))
    cm = _make_manager(tmp)
    cid = _seed_job(cm)

    ctx, label = cm._build_doubt_context(cm.jobs[cid], {
        "scope": "block",
        "block_id": "B22",
        "selection": "nx.DiGraph()",
    })
    assert "B22" in label
    assert "RepoSymbolicGraph Init" in ctx
    assert "L679:     self.module_graph = nx.DiGraph()" in ctx
    assert "NetworkX DiGraph" in ctx
    assert "Tree-sitter instead of ast" in ctx
    assert "nx.DiGraph()" in ctx
    assert "Graph initialized: 12 nodes" in ctx
    assert "OTHER BLOCKS IN CODEBASE" not in ctx
    assert "BLOCKS INDEX:" not in ctx

    pieces: list[tuple[str, str]] = []
    res = asyncio.run(cm.ask_doubt(cid, {
        "question": "Why use nx.DiGraph here instead of an undirected graph?",
        "scope": "block",
        "block_id": "B22",
        "history": [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}],
    }, on_piece=lambda k, s: pieces.append((k, s))))
    assert res["answer"]
    assert res["anchor"] == label
    assert pieces and pieces[0][0] == "text"

    # Whole-codebase scope works too
    ctx_all, label_all = cm._build_doubt_context(cm.jobs[cid], {"scope": "codebase"})
    assert "SIVA Core Architecture" in label_all
    assert "Training & Optimization Pipeline" in ctx_all
    assert "BLOCKS INDEX:" in ctx_all


def test_interactive_priority_throttles_without_stopping_bg() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sabha-prio-"))
    cm = _make_manager(tmp)

    async def run() -> None:
        assert cm._bg_limit() == 6
        await cm._begin_interactive()
        assert cm._bg_limit() == 2  # throttled for user speed, never 0 so bg keeps moving
        await cm._acquire_bg_slot("m1")
        await cm._acquire_bg_slot("m1")
        assert cm._bg_in_flight["m1"] == 2
        await cm._end_interactive()
        assert cm._bg_limit() == 6
        await cm._release_bg_slot("m1")
        await cm._release_bg_slot("m1")
        assert cm._bg_in_flight["m1"] == 0

    asyncio.run(run())


def test_rename_persists_to_disk() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sabha-rename-"))
    cm = _make_manager(tmp)
    cid = _seed_job(cm)
    upd = cm.rename(cid, "  SIVA v3 · Core & Conformal Calibration  ")
    assert upd["title"] == "SIVA v3 · Core & Conformal Calibration"
    assert cm.jobs[cid]["title"] == "SIVA v3 · Core & Conformal Calibration"
    assert cm.jobs[cid]["doc"]["title"] == "SIVA v3 · Core & Conformal Calibration"
    # Verify persisted on disk
    cm2 = _make_manager(tmp)
    assert cm2.jobs[cid]["title"] == "SIVA v3 · Core & Conformal Calibration"


if __name__ == "__main__":
    test_doubt_context_and_ask_demo()
    test_interactive_priority_throttles_without_stopping_bg()
    test_rename_persists_to_disk()
    print("ALL CODEX ASK/DRAFT/RENAME TESTS PASSED")
