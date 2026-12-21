"""Tests for Codex seen/done checkmarks (blocks, cells, files, systems) and click-only SeeEverything."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sabha.codex import CodexManager  # noqa: E402
from sabha.codex_export import render_html  # noqa: E402


def _make_manager(tmp: Path) -> CodexManager:
    hub = SimpleNamespace(
        cfg=SimpleNamespace(data_dir=tmp, demo=True),
        drive=None,
        bus=SimpleNamespace(emit=lambda *a, **k: None),
        store=SimpleNamespace(models={}),
        settings=SimpleNamespace(get=lambda k, d="": d),
    )
    return CodexManager(hub)


def test_seen_cascade_reconcile_and_persist() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sabha-seen-"))
    cm = _make_manager(tmp)
    cid = "cx_seen_test"
    cm.jobs[cid] = {
        "id": cid,
        "title": "Demo Repo",
        "status": "done",
        "created": 100,
        "updated": 100,
        "doc": {
            "source_type": "repo",
            "stats": {"cells": 2, "code_lines": 10, "files": 2},
            "repo": {"url": "https://github.com/a/b", "sha": "abc", "files": [{"path": "a.py"}, {"path": "b.py"}]},
            "cells": [
                {"index": 0, "path": "a.py", "label": "a.py", "title": "a.py", "start_line": 1, "end_line": 5, "page_start": 1, "lines": [{"n": 1, "text": "x = 1"}]},
                {"index": 1, "path": "b.py", "label": "b.py", "title": "b.py", "start_line": 6, "end_line": 10, "page_start": 1, "lines": [{"n": 6, "text": "y = 2"}]},
            ],
        },
        "blocks": [
            {"id": "B1", "title": "Init", "cell_index": 0, "cell_label": "a.py", "start_line": 1, "end_line": 2, "hue": "sky", "core_purpose": "init", "multiblock_id": "M1"},
            {"id": "B2", "title": "Run", "cell_index": 0, "cell_label": "a.py", "start_line": 3, "end_line": 5, "hue": "sky", "core_purpose": "run", "multiblock_id": "M1"},
            {"id": "B3", "title": "Eval", "cell_index": 1, "cell_label": "b.py", "start_line": 6, "end_line": 10, "hue": "mint", "core_purpose": "eval", "multiblock_id": "M1"},
        ],
        "multiblocks": [{"id": "M1", "title": "Core", "hue": "sky", "block_ids": ["B1", "B2", "B3"], "start_line": 1, "end_line": 10, "core_purpose": "core"}],
        "relations": [{"from": "B1", "to": "B2", "kind": "feeds", "why": "passes x", "src": "code"}],
        "line_explanations": {},
        "notes": [],
        "seen": {"blocks": [], "cells": [], "files": []},
    }

    # 1) Mark B1 done -> cell 0 not yet done (B2 remaining)
    r1 = cm.set_seen(cid, {"block_id": "B1", "done": True})
    assert r1["seen"]["blocks"] == ["B1"], r1
    assert r1["seen"]["cells"] == [], r1
    assert r1["seen"]["files"] == [], r1
    assert r1["counts"]["seen_blocks"] == 1

    # 2) Mark B2 done -> cell 0 and a.py auto-reconcile to done
    r2 = cm.set_seen(cid, {"block_id": "B2", "done": True})
    assert r2["seen"]["blocks"] == ["B1", "B2"], r2
    assert r2["seen"]["cells"] == [0], r2
    assert r2["seen"]["files"] == ["a.py"], r2

    # 3) Unmark B1 -> cell 0 and a.py auto-unmark
    r3 = cm.set_seen(cid, {"block_id": "B1", "done": False})
    assert r3["seen"]["blocks"] == ["B2"], r3
    assert r3["seen"]["cells"] == [], r3
    assert r3["seen"]["files"] == [], r3

    # 4) Mark file b.py done -> cascades to cell 1 and B3
    r4 = cm.set_seen(cid, {"file": "b.py", "done": True})
    assert set(r4["seen"]["blocks"]) == {"B2", "B3"}, r4
    assert r4["seen"]["cells"] == [1], r4
    assert r4["seen"]["files"] == ["b.py"], r4

    # 5) Mark multiblock M1 done -> marks all blocks, cells, and files
    r5 = cm.set_seen(cid, {"multiblock_id": "M1", "done": True})
    assert r5["seen"]["blocks"] == ["B1", "B2", "B3"], r5
    assert r5["seen"]["cells"] == [0, 1], r5
    assert r5["seen"]["files"] == ["a.py", "b.py"], r5

    # 6) Reload from disk preserves seen state
    cm2 = _make_manager(tmp)
    loaded = cm2.get(cid)
    assert loaded["seen"] == r5["seen"], loaded["seen"]

    # 7) Exported HTML includes seen checkmarks and click-only SeeEverything (no hover pop)
    html = render_html(loaded)
    assert "data-done-cell=" in html
    assert "data-done-blk=" in html
    assert "se-insp-panel" in html
    assert "onmouseenter" not in html, "Hover dimming/popup should be removed in exported SeeEverything"


def test_constellation_click_only_source() -> None:
    src = Path(os.path.join(os.path.dirname(__file__), "..", "web", "js", "constellation.js")).read_text(encoding="utf-8")
    assert "const f = selected || hover;" not in src, "Hover must not trigger focus dimming in SeeEverything"
    assert "const f = selected;" in src
    assert "drawCheckBadge" in src
    assert "onToggleSeen" in src


def test_colab_secret_not_blocked_by_kaggle_dir() -> None:
    import types
    import unittest.mock as mock
    import sabha.box as box

    fake_userdata = types.ModuleType("google.colab.userdata")
    fake_userdata.get = lambda name: "hf_test_colab_secret_123" if name == "HF_TOKEN" else ""
    fake_colab = types.ModuleType("google.colab")
    fake_colab.userdata = fake_userdata
    fake_google = types.ModuleType("google")
    fake_google.colab = fake_colab

    env_clean = {k: v for k, v in os.environ.items() if not k.startswith(("KAGGLE_", "HF_TOKEN", "SABHA_COLAB_SECRETS", "SABHA_MODE", "SABHA_JOIN"))}
    env_clean["COLAB_RELEASE_TAG"] = "release-colab-test"
    with mock.patch.dict(os.environ, env_clean, clear=True), \
         mock.patch("os.path.isdir", side_effect=lambda p: p in ("/kaggle", "/kaggle/working", "/content/sample_data")), \
         mock.patch.dict(sys.modules, {"google": fake_google, "google.colab": fake_colab, "google.colab.userdata": fake_userdata}):
        assert not box._is_kaggle(), "Colab runtime with /kaggle dir must not be misclassified as Kaggle"
        assert box.secret("HF_TOKEN") == "hf_test_colab_secret_123"


def test_page_marks_and_eye_comfort_themes() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="sabha-marks-"))
    cm = _make_manager(tmp)
    cid = "cx_mark_test"
    cm.jobs[cid] = {
        "id": cid,
        "title": "Monograph PDF",
        "status": "done",
        "created": 200,
        "updated": 200,
        "doc": {
            "source_type": "pdf",
            "stats": {"cells": 2, "code_lines": 10},
            "cells": [
                {"index": 0, "label": "Cell 0", "title": "Setup", "start_line": 1, "end_line": 5, "page_start": 3, "lines": [{"n": 1, "text": "x = 1"}]},
                {"index": 1, "label": "Cell 1", "title": "Train", "start_line": 6, "end_line": 10, "page_start": 7, "lines": [{"n": 6, "text": "y = 2"}]},
            ],
        },
        "blocks": [
            {"id": "B1", "title": "Setup", "cell_index": 0, "cell_label": "Cell 0", "start_line": 1, "end_line": 5, "hue": "sky", "core_purpose": "setup", "multiblock_id": "M1"},
        ],
        "multiblocks": [{"id": "M1", "title": "Core", "hue": "sky", "block_ids": ["B1"], "start_line": 1, "end_line": 5, "core_purpose": "core"}],
        "relations": [],
        "line_explanations": {},
        "notes": [],
        "seen": {"blocks": [], "cells": [], "files": []},
        "page_marks": [],
    }

    r1 = cm.toggle_mark(cid, {"cell_index": 1})
    assert len(r1["page_marks"]) == 1
    assert r1["page_marks"][0]["key"] == "cell:1"
    assert r1["page_marks"][0]["page"] == 7
    assert "p.7" in r1["page_marks"][0]["label"]
    assert r1["counts"]["page_marks"] == 1

    # Add a block mark (becomes latest)
    r2 = cm.toggle_mark(cid, {"block_id": "B1"})
    assert len(r2["page_marks"]) == 2
    assert r2["page_marks"][0]["key"] == "blk:B1"
    assert cm._summary(cm.jobs[cid])["latest_mark"]["key"] == "blk:B1"

    # Toggle cell:1 off
    r3 = cm.toggle_mark(cid, {"cell_index": 1})
    assert [m["key"] for m in r3["page_marks"]] == ["blk:B1"]

    # Reload from disk preserves page marks
    cm2 = _make_manager(tmp)
    loaded = cm2.get(cid)
    assert [m["key"] for m in loaded["page_marks"]] == ["blk:B1"]

    # Exported HTML has page mark button and sepia/sage/eink themes
    html = render_html(loaded)
    assert "data-mark-cell=" in html
    assert 'data-theme="sepia"' in html
    assert 'data-theme="sage"' in html
    assert 'data-theme="eink"' in html

    # Web app CSS & JS define all 6 themes
    noir_css = Path(os.path.join(os.path.dirname(__file__), "..", "web", "css", "noir.css")).read_text(encoding="utf-8")
    for tid in ("light", "paper", "sepia", "sage", "eink", "dark"):
        assert f'data-theme="{tid}"' in noir_css, f"Missing theme {tid} in noir.css"


def test_stress_marks_seen_and_jump_invariants() -> None:
    """Stress test rapid seen/mark toggles, cell_index=0 edge cases, and jump/legend invariants."""
    tmp = Path(tempfile.mkdtemp(prefix="sabha-stress-"))
    cm = _make_manager(tmp)
    cid = "cx_stress"
    n_cells = 30
    cells = []
    blocks = []
    ln = 1
    for ci in range(n_cells):
        c_start = ln
        c_lines = [{"n": ln + k, "text": f"x_{ci}_{k} = {k}"} for k in range(40)]
        ln += 40
        cells.append({"index": ci, "label": f"Cell {ci:02d}", "title": f"Section {ci}", "start_line": c_start, "end_line": ln - 1, "page_start": ci + 1, "lines": c_lines})
        for bi in range(4):
            bid = f"B{ci * 4 + bi + 1}"
            b_start = c_start + bi * 10
            blocks.append({"id": bid, "title": f"Block {bid}", "cell_index": ci, "cell_label": f"Cell {ci:02d}", "start_line": b_start, "end_line": b_start + 9, "hue": "sky", "core_purpose": "work", "multiblock_id": "M1"})
    cm.jobs[cid] = {
        "id": cid, "title": "Stress 30-Cell Notebook", "status": "done", "created": 300, "updated": 300,
        "doc": {"source_type": "notebook", "stats": {"cells": n_cells, "code_lines": n_cells * 40}, "cells": cells},
        "blocks": blocks,
        "multiblocks": [{"id": "M1", "title": "All", "hue": "sky", "block_ids": [b["id"] for b in blocks], "start_line": 1, "end_line": ln - 1, "core_purpose": "all"}],
        "relations": [{"from": blocks[i]["id"], "to": blocks[i + 1]["id"], "kind": "feeds", "why": "next", "src": "code"} for i in range(len(blocks) - 1)],
        "line_explanations": {}, "notes": [], "seen": {"blocks": [], "cells": [], "files": []}, "page_marks": [],
    }

    # Cell 0 falsy-index edge case
    r0 = cm.toggle_mark(cid, {"cell_index": 0})
    assert r0["page_marks"][0]["key"] == "cell:0" and r0["page_marks"][0]["cell_index"] == 0
    s0 = cm.set_seen(cid, {"cell_index": 0, "done": True})
    assert 0 in s0["seen"]["cells"] and {"B1", "B2", "B3", "B4"}.issubset(set(s0["seen"]["blocks"]))

    # Rapidly mark 65 blocks (capped at 60 without crashing or duplicates)
    for b in blocks[:65]:
        cm.toggle_mark(cid, {"block_id": b["id"], "marked": True})
    loaded = CodexManager(cm.hub).get(cid)
    assert len(loaded["page_marks"]) == 60
    assert len({m["key"] for m in loaded["page_marks"]}) == 60

    # Clear all marks cleanly
    rc = cm.toggle_mark(cid, {"clear_all": True})
    assert rc["page_marks"] == []

    # Verify JS invariants: LINKS legend has Page marks filter, jumpToBlock uses scrollToExact & Clean Code fallback
    c_src = Path(os.path.join(os.path.dirname(__file__), "..", "web", "js", "constellation.js")).read_text(encoding="utf-8")
    x_src = Path(os.path.join(os.path.dirname(__file__), "..", "web", "js", "codex.js")).read_text(encoding="utf-8")
    assert "se-lg-mark" in c_src and "marksOnly" in c_src
    assert "scrollToExact" in x_src and "contain-intrinsic-size" in x_src
    assert "cx-loc-" in x_src and "offsetParent !== null" in x_src


if __name__ == "__main__":
    test_seen_cascade_reconcile_and_persist()
    test_constellation_click_only_source()
    test_colab_secret_not_blocked_by_kaggle_dir()
    test_page_marks_and_eye_comfort_themes()
    test_stress_marks_seen_and_jump_invariants()
    print("ALL PASS: test_codex_seen_and_click_map")
