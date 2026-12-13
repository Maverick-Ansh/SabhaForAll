"""Offline regression tests for Desk document review."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sabha import desk_review
from sabha.desk import Desk
from sabha.drive import Drive
from sabha.util import ApiError


def source(folder, name, texts):
    path = folder / (name + ".json")
    path.write_text(json.dumps([{"n": n, "text": text} for n, text in enumerate(texts, 1)]))
    return dict(name=name, text_path=str(path), kind="doc", status="ready", mtime=1)


def make_desk(folder, entries):
    files = {e["name"]: e for e in entries}
    hub = SimpleNamespace(cfg=SimpleNamespace(data_dir=folder), bus=Mock(),
                          drive=SimpleNamespace(index=files, get=files.__getitem__))
    desk = Desk(hub)
    desk.backup = Mock()
    return desk


def test_500_sources_checkpoint_and_export(tmp_path):
    async def scenario():
        entries = [source(tmp_path, f"item{i}.txt", ["Project update. " * 30, f"Audit deadline is April {i}."])
                   for i in range(498)]
        entries += [source(tmp_path, "copy.md", ["Project update. " * 30, "Audit deadline is April 0."]),
                    source(tmp_path, "scan.pdf", [" "])]
        desk = make_desk(tmp_path, entries)
        request = dict(mode="review", files=list(desk.hub.drive.index), goal="audit deadline")
        with pytest.raises(ApiError):
            desk.create({**request, "files": request["files"] + ["extra.txt"]})
        jid = desk.create(request)["id"]
        desk.stop(jid, "now")
        await desk.loops[jid]
        assert desk.job(jid)["status"] == "stopped"
        desk.resume(jid, {})
        while not desk.loops[jid].done():
            detail = desk.detail(jid)
            assert all(row.get("id") for row in detail["sources"])
            await asyncio.sleep(.005)
        await desk.loops[jid]
        assert jid not in desk.review_progress
        d = desk.detail(jid)
        assert d["job"]["status"] == "finished"
        assert d["job"]["stats"]["readable"] == 498
        assert d["sources"][498]["duplicate"] == 1
        assert "OCR" in d["sources"][499]["error"]
        for i, row in enumerate(d["sources"][:498]):
            best = row["evidence"][0]
            assert best["page"] == 2 and best["quote"] == f"Audit deadline is April {i}."
        out = desk.dir(jid) / "work" / "out"
        assert json.loads((out / "sources.json").read_text("utf8")) == d["sources"]
        assert "Duplicate of [1]" in (out / "review.csv").read_text("utf-8-sig")

    asyncio.run(scenario())


def test_untrusted_cells_and_missing_text(tmp_path):
    assert desk_review.safe("  =1+2").startswith("'")
    assert desk_review.safe("@abc").startswith("'")
    with pytest.raises(ValueError):
        desk_review.extract(source(tmp_path, "empty", [""]), "")


def test_independent_uploads_and_cache_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    drive = Drive(tmp_path)
    for name in ["report2.txt", "report.txt", "report.md"]:
        drive.put_chunk(name, 0, 5, b"hello", create_only=True, upload_id="test-123")
    with pytest.raises(ApiError):
        drive.put_chunk("report.txt", 0, 3, b"bad", create_only=True, upload_id="12345678")
    for _ in range(500):
        if all(e["status"] == "ready" for e in drive.index.values()):
            break
        time.sleep(.01)
    assert len({e["text_path"] for e in drive.index.values()}) == 3
    drive.delete("report.txt")
    assert all(Path(e["text_path"]).exists() for e in drive.index.values())


def test_synthesis_rejects_fabricated_sources(tmp_path):
    async def scenario():
        entries = [source(tmp_path, f"{i}.txt", [f"Audit {i} is due by May."]) for i in range(11)]
        desk = make_desk(tmp_path, entries)
        calls = []

        async def ask(job, system, prompt, *args):
            evidence = json.loads(prompt)["excerpts"]
            calls.append(list(evidence))
            return json.dumps({"points": [{"text": "invented", "sources": [999]},
                                          {"text": "invented 999999", "sources": [1]},
                                          {"text": "Audit due", "sources": [int(next(iter(evidence)))]}]})

        desk._ask = ask
        jid = desk.create(dict(mode="review", files=list(desk.hub.drive.index), synthesis=True))["id"]
        await desk.loops[jid]
        assert [len(c) for c in calls] == [10, 1, 2]
        report = desk.detail(jid)["report"]
        assert "invented" not in report and report.count("Audit due") == 1

    asyncio.run(scenario())


def test_mixed_workbook_export(tmp_path):
    import duckdb
    import openpyxl
    import os

    parquet = tmp_path / "sales.parquet"
    con = duckdb.connect()
    con.execute("CREATE TABLE data AS SELECT * FROM (VALUES (1, 'A'), (1, 'A'), (2, NULL)) AS t(id, owner)")
    con.table("data").write_parquet(os.fspath(parquet))
    con.close()
    table = dict(name="sales", sheet="=unsafe", parquet=str(parquet))
    entry = dict(name="sales.xlsx", kind="table", status="ready", mtime=1, tables=[table])

    async def scenario():
        desk = make_desk(tmp_path, [entry, source(tmp_path, "policy.txt", ["Owners must approve sales."])])
        jid = desk.create(dict(mode="review", files=["sales.xlsx", "policy.txt"]))["id"]
        await desk.loops[jid]
        detail = desk.detail(jid)
        assert detail["job"]["stats"]["sheets"] == 1
        audit = detail["sources"][0]["audits"][0]
        assert audit["duplicates"] == 1 and audit["missing"] == {"owner": 1}
        book = openpyxl.load_workbook(desk.dir(jid) / "work" / "out" / "review.xlsx")
        assert book["Sheet checks"]["B2"].data_type == "s"
        assert book["Evidence"].max_row == 3
        book.close()

    asyncio.run(scenario())


def test_numeric_support_is_per_source():
    evidence = {1: ["Pay by 21 June."], 2: ["Pay by 5 June. Escalate after 21 days."]}
    assert desk_review.supported_ids("Pay by 21 June.", [1, 2], evidence) == [1]
    assert desk_review.supported_ids("Pay by 15 June.", [1, 2], evidence) == []


def test_model_output_formats():
    points = [{"text": "Review owners", "sources": [1]}, {"text": "Escalate missing payments", "sources": [2]}]
    assert desk_review.parse_points(json.dumps({"points": points})) == points
    assert desk_review.parse_points(json.dumps(points)) == points
    assert desk_review.parse_points("No usable JSON") == []
    assert desk_review.parse_points(json.dumps(points)[:-6]) == points[:1]


def test_large_reader_only_selects_real_sources():
    evidence = {12: ["Amount 452."]}
    for invalid in ("0", "13", "12 or 13", "452", "12.0"):
        assert desk_review.select_point(invalid, evidence) == []
    assert desk_review.select_point("12", evidence)[0]["text"] == "Amount 452."


def test_large_review_goal_correction_and_lead_limits(tmp_path):
    async def scenario():
        entries = [source(tmp_path, f"{i}.txt", [
            ("Confirm signed delivery receipts." if i % 10 == 1 else "Other details.") + f" Reference {i}."
        ]) for i in range(201)]
        desk = make_desk(tmp_path, entries)
        async def ask(job, system, prompt, limit, step):
            data = json.loads(prompt)
            if step == "review-batch":
                return next(iter(data["excerpts"]))
            assert len(prompt.encode()) < 12500
            return '{"points":[]}'
        desk._ask = ask
        jid = desk.create(dict(mode="review", files=list(desk.hub.drive.index),
                               goal="signed delivery receipts", synthesis=True))["id"]
        await desk.loops[jid]
        stats = desk.job(jid)["stats"]["model_batches"]
        assert stats["attempted"] == stats["accepted"] == 21
        assert stats["goal_overrides"] == 20
        points = json.loads((desk.dir(jid) / "work/out/observations.json").read_text("utf-8"))
        assert points[0]["method"] == "goal match" and points[0]["sources"][0] == 2
    asyncio.run(scenario())
