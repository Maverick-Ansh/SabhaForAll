"""Tests for portable `.sabha` offline bundle export (Study + Codex) and batch Lantern packing."""

from __future__ import annotations

import asyncio
import json
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from sabha.bundle import MIME_SABHA, build_codex_bundle, build_study_bundle, inspect_bundle, safe_bundle_filename
from sabha.study import StudyManager


def _make_stub_hub(tmp_path: Path):
    cfg = SimpleNamespace(data_dir=tmp_path, demo=True)
    mock_model = {
        "id": "m_mock",
        "name": "Mock",
        "kind": "mock",
        "status": "ready",
        "capabilities": ["chat"],
    }
    hub = SimpleNamespace(
        cfg=cfg,
        http=None,
        bus=None,
        router=None,
        store=SimpleNamespace(models={"m_mock": mock_model}),
        drive=None,
    )
    return hub


def test_safe_bundle_filename():
    assert safe_bundle_filename("Attention Is All You Need", "st_1") == "Attention_Is_All_You_Need.sabha"
    assert safe_bundle_filename("Maverick-Ansh/agy-research-archive", "cx_1") == "Maverick-Ansh_agy-research-archive.sabha"
    assert safe_bundle_filename("   ", "fallback_id") == "fallback_id.sabha"


def test_study_bundle_roundtrip_and_explain_all(tmp_path: Path):
    hub = _make_stub_hub(tmp_path)
    mgr = StudyManager(hub)

    sid = "st_offline1"
    sdir = mgr._dir(sid)
    (sdir / "assets").mkdir(parents=True, exist_ok=True)
    (sdir / "source.pdf").write_bytes(b"%PDF-1.4\n%fake-pdf-bytes\n%%EOF\n")
    (sdir / "assets" / "fig_1.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")

    paper = {
        "title": "Test Offline Paper",
        "authors": ["A. Researcher", "B. Scientist"],
        "url": "https://arxiv.org/abs/1706.03762",
        "abstract": "An abstract about transformers.",
        "sections": [{"title": "Introduction", "first": 0}],
        "paras": [
            {"i": 0, "sec": 0, "kind": "p", "text": "Self-attention relates all positions directly.", "page": 1, "bbox": [0.1, 0.1, 0.9, 0.2]},
            {"i": 1, "sec": 0, "kind": "eq", "text": "Attention(Q,K,V) = softmax(QK^T / sqrt(d_k)) V", "page": 1, "bbox": [0.1, 0.25, 0.9, 0.35]},
            {"i": 2, "sec": 0, "kind": "fig", "text": "Figure 1: Model architecture.", "caption": "Figure 1: Model architecture.", "img": "fig_1.png", "page": 2, "bbox": [0.1, 0.1, 0.9, 0.5]},
        ],
        "has_pdf": True,
        "page_count": 2,
        "page_sizes": [[612, 792], [612, 792]],
        "n_figures": 1,
        "n_equations": 1,
    }
    (sdir / "paper.json").write_text(json.dumps(paper), encoding="utf-8")

    st = mgr._new_study_record(title="Test Offline Paper", source="1706.03762", question="", want=["atlas", "lantern"])
    st["id"] = sid
    st["status"] = "ready"
    st["paper"] = {
        "title": paper["title"],
        "authors": paper["authors"],
        "abstract": paper["abstract"],
        "page_count": 2,
        "has_pdf": True,
    }
    mgr.studies[sid] = st
    mgr._save(st, emit=False)

    # Save a yellow-spotlight region
    mgr._save_region(sid, {
        "id": "rg_1",
        "img": "fig_1.png",
        "page": 2,
        "bbox": [0.1, 0.1, 0.9, 0.5],
        "kind": "figure",
        "caption": "Figure 1: Model architecture.",
        "extracted_text": "Encoder Decoder",
        "text": "**What this figure shows** An encoder-decoder architecture.",
        "ts": 123456.0,
    })

    # Run batch explain_all against the mock model
    async def _run_pack():
        res = mgr.explain_all(sid)
        assert res["ok"] is True
        assert res["total"] == 3
        task = mgr._pack_tasks.get(sid)
        if task is not None:
            await task

    asyncio.run(_run_pack())
    explains = mgr._explained(sid)
    assert set(explains.keys()) == {"0", "1", "2"}

    raw, fname = mgr.export_bundle(sid)
    assert fname == "Test_Offline_Paper.sabha"
    info = inspect_bundle(raw)
    m = info["manifest"]
    assert m["format"] == "sabha"
    assert m["kind"] == "study"
    assert m["has_pdf"] is True
    assert m["stats"]["pages"] == 2
    assert m["stats"]["explained"] == 3
    assert m["stats"]["regions"] == 1
    assert "source.pdf" in info["members"]
    assert "assets/fig_1.png" in info["members"]
    assert "regions.json" in info["members"]

    # Ensure source.pdf is stored uncompressed for fast mobile unpack
    with zipfile.ZipFile(BytesIO(raw), "r") as zf:
        assert zf.getinfo("source.pdf").compress_type == zipfile.ZIP_STORED
        assert json.loads(zf.read("explains.json")) == explains
        assert len(json.loads(zf.read("regions.json"))) == 1


def test_codex_bundle_roundtrip():
    art = {
        "id": "cx_abc123",
        "title": "Maverick-Ansh/agy-research-archive",
        "created": 1700000000.0,
        "doc": {
            "title": "Maverick-Ansh/agy-research-archive",
            "source_type": "repo",
            "stats": {"files": 2, "cells": 3, "total_lines": 25},
            "repo": {
                "owner": "Maverick-Ansh",
                "repo": "agy-research-archive",
                "files": [
                    {"path": "nb.ipynb", "cells": [0, 1], "lines": 15},
                    {"path": "core.py", "cells": [2], "lines": 10},
                ],
            },
            "cells": [
                {"index": 0, "path": "nb.ipynb", "cell_type": "markdown", "lines": [{"n": 1, "text": "# SIVA Overview"}]},
                {"index": 1, "path": "nb.ipynb", "execution_count": 1, "lines": [{"n": 2, "text": "x = 42"}, {"n": 3, "text": "print(x)"}], "output": "42\n"},
                {"index": 2, "path": "core.py", "start_line": 4, "end_line": 5, "lines": [{"n": 4, "text": "def run(x):"}, {"n": 5, "text": "    return x * 2"}]},
            ],
        },
        "line_explanations": {
            "2": {"short": "Set x", "detail": "Assigns 42 to x."},
            "3": {"short": "Print x", "detail": "Prints x."},
            "4": {"short": "Define run", "detail": "Defines run helper."},
        },
        "blocks": [
            {"id": "B1", "title": "Runner", "cell_index": 2, "cell_label": "core.py", "start_line": 4, "end_line": 5, "core_purpose": "Doubles input."},
        ],
        "multiblocks": [{"id": "MB01", "title": "Core Pipeline", "core_purpose": "Core loop.", "block_ids": ["B1"]}],
        "relations": [{"from": "B1", "to": "B1", "kind": "invokes", "why": "self test"}],
        "notes": [{"id": "n1", "kind": "idea", "text": "Try fp8"}],
    }
    raw = build_codex_bundle(art)
    info = inspect_bundle(raw)
    m = info["manifest"]
    assert m["format"] == "sabha"
    assert m["kind"] == "codex"
    assert m["stats"]["files"] == 2
    assert m["stats"]["cells"] == 3
    assert m["stats"]["lines"] == 25
    assert m["stats"]["explained_lines"] == 3
    assert m["stats"]["blocks"] == 1
    assert m["stats"]["relations"] == 1
    assert MIME_SABHA == "application/vnd.sabha+zip"
    with zipfile.ZipFile(BytesIO(raw), "r") as zf:
        parsed = json.loads(zf.read("artifact.json"))
        assert parsed["doc"]["cells"][0]["cell_type"] == "markdown"
        assert parsed["line_explanations"]["2"]["detail"] == "Assigns 42 to x."


def test_link_paths_allow_sabha_downloads():
    from sabha.server import _LINK_PATHS

    assert _LINK_PATHS.match("/api/studies/st_abc123/export.sabha")
    assert _LINK_PATHS.match("/api/codex/cx_abc123/export.sabha")
    assert _LINK_PATHS.match("/api/codex/cx_abc123/artifact.html")
    assert _LINK_PATHS.match("/api/codex/cx_abc123/artifact.json")

