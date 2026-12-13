"""A new Colab or Kaggle session starts empty: the cloud copy must bring jobs, reviews and decisions back."""
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import sabha.drive as drive_mod
from sabha.desk import Desk


class Cloud:
    """The Hugging Face dataset, in memory: repo path -> bytes."""

    def __init__(self):
        self.store = {}
        self.state = {"linked": True, "repo": "someone/sabha-drive"}
        self.lock = threading.Lock()

    def token(self):
        return "hf_test"

    def link(self):
        pass

    def api(self):
        return SimpleNamespace(list_repo_files=lambda repo, repo_type: list(self.store))

    def mirror_later(self, items, message):
        for dest, src in items.items():
            if isinstance(src, (bytes, bytearray)):
                self.store[dest] = bytes(src)
            elif Path(src).exists():
                self.store[dest] = Path(src).read_bytes()

    def download(self, repo, filename, repo_type, token, local_dir):
        out = Path(local_dir) / filename
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(self.store[filename])
        return str(out)


def box(tmp, cloud, monkeypatch):
    monkeypatch.setattr(drive_mod, "_hf_symbols", lambda: (None, None, cloud.download))
    hub = SimpleNamespace(cfg=SimpleNamespace(data_dir=str(tmp)), drive=SimpleNamespace(sync=cloud))
    return Desk(hub)


def test_review_and_decisions_come_back_on_a_new_box(tmp_path, monkeypatch):
    cloud = Cloud()
    first = tmp_path / "box1" / "desk" / "dj_abc123"
    first.mkdir(parents=True)
    job = dict(id="dj_abc123", mode="review", title="GST reconciliation", status="running", key="secret",
               key_since=1.0, created=1.0, files=["purchases.xlsx"], versions={})
    (first / "job.json").write_text(json.dumps(job))
    (first / "review.json").write_text("[]")
    (first / "work").mkdir()
    con = sqlite3.connect(first / "guide.sqlite")
    con.execute("CREATE TABLE decisions(fingerprint TEXT PRIMARY KEY, state TEXT, note TEXT, revision INTEGER, changed REAL)")
    con.execute("INSERT INTO decisions VALUES ('f1', 'follow-up', 'Ask the vendor for a credit note', 1, 2.0)")
    con.commit()
    con.close()

    a = box(tmp_path / "box1", cloud, monkeypatch)
    a.backup(a.jobs["dj_abc123"], final=True)
    assert "desk/dj_abc123/guide.sqlite" in cloud.store and "desk/dj_abc123/review.json" in cloud.store
    assert b"secret" not in cloud.store["desk/dj_abc123/job.json"]  # the signing key never leaves the box

    cloud.store["desk/dj_evil/job.json"] = b'{"id": "dj_evil"}'
    cloud.store["desk/dj_evil/../../escape.txt"] = b"no"

    b = box(tmp_path / "box2", cloud, monkeypatch)
    assert b.jobs == {}
    assert b.restore() == ["dj_abc123", "dj_evil"]
    back = b.jobs["dj_abc123"]
    assert back["status"] == "stopped" and "Restored" in back["error"] and back["key"] != "secret"
    note = sqlite3.connect(b.dir("dj_abc123") / "guide.sqlite").execute("SELECT note FROM decisions").fetchone()[0]
    assert note == "Ask the vendor for a credit note"
    assert not (tmp_path / "box2" / "escape.txt").exists() and not (tmp_path / "escape.txt").exists()
    assert not any(p.name.startswith(".restore-") for p in (tmp_path / "box2" / "desk").iterdir())
    assert b.restore() == []  # a job this box already has is left alone
