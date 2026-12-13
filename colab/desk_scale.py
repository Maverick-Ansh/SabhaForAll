"""Opt-in stress workload for a dedicated Colab Desk drive on port 8788."""
import argparse
import io
import json
import random
import time
import uuid
import zipfile
from pathlib import Path

import requests

BASE = "http://127.0.0.1:8788/api/"
HOME = Path("/content/desk-scale")
GOAL = ("Find current payment holds. For each group report only the current hold, "
        "copy its exact case ID, amount and deadline and cite only the affected source. "
        "Ignore historical figures and cleared cases.")


def fixture(i):
    """One active exception in each group of ten, with a rotating source position."""
    rng = random.Random(707 + i)
    batch, pos = divmod(i - 1, 10)
    held = pos == (6 if not batch else (batch * 7 + 3) % 10)
    case = f"REF-{30000 + i}"
    amount = rng.randint(15000, 99999)
    date = f"{rng.randint(1,28)} {rng.choice(['March', 'April', 'May', 'June', 'November'])}"
    previous = amount + 901
    topics = ["dispatch", "licensing", "maintenance", "rent", "inventory", "travel"]
    topic = rng.choice(topics)
    pages = []
    for n in range(6):
        lines = [f"{case} | {topic} | record {n + 1}"]
        for k in range(27):
            lines.append(f"Log {n + 1}.{k} - Team {rng.randrange(100)} checked {topic} entry {rng.randrange(100000)} against the archived register.")
        pages.append(lines)
    pages[0].insert(1, f"Historical amount {previous} was superseded. The previous date 31 January is void.")
    if held:
        sentence = f"Current payment hold for {case}: amount {amount}, deadline {date}."
    else:
        sentence = f"Case {case} cleared. Payment of {amount} was completed on {date}."
    pages[-1].append(sentence)
    ext = ["pdf", "docx", "txt", "md", "txt"][i % 5]
    buf = io.BytesIO()
    if ext == "pdf":
        from reportlab.pdfgen.canvas import Canvas
        pdf = Canvas(buf, pagesize=(612, 792))
        for lines in pages:
            pdf.setFont("Helvetica", 10)
            for n, line in enumerate(lines):
                pdf.drawString(20, 758 - n * 24, line)
            pdf.showPage()
        pdf.save()
    elif ext == "docx":
        from docx import Document
        doc = Document()
        for n, lines in enumerate(pages):
            if n:
                doc.add_page_break()
            doc.add_paragraph(" ".join(lines))
        doc.save(buf)
    else:
        buf.write("\n\n".join(" ".join(lines) for lines in pages).encode())
    return f"case_{i:03d}.{ext}", buf.getvalue(), dict(held=held, case=case, amount=amount, date=date, text=sentence)


def get(path):
    r = requests.get(BASE + path, timeout=120)
    r.raise_for_status()
    return r.json()


def upload():
    started = time.monotonic()
    have = {f["name"] for f in get("drive")["files"]}
    truth = {}
    size = 0
    for i in range(1, 501):
        if i <= 3:
            name = ["climate.pdf", "commission.pdf", "fcic.pdf"][i - 1]
            data, info = (Path("/content") / name).read_bytes(), {}
        else:
            name, data, info = fixture(i)
        truth[name] = info
        size += len(data)
        if name in have:
            continue
        uid = uuid.uuid4().hex
        for off in range(0, len(data), 4 * 2**20):
            r = requests.post(BASE + "drive/upload", params=dict(upload=uid, name=name, total=len(data), offset=off),
                              data=data[off:off + 4 * 2**20], timeout=120)
            r.raise_for_status()
        if i % 100 == 0:
            print("Uploaded", i, round(time.monotonic() - started, 2), flush=True)
    (HOME / "truth.json").write_text(json.dumps(truth))
    for _ in range(300):
        files = get("drive")["files"]
        if not any(f["status"] in ("new", "ingesting") for f in files):
            break
        time.sleep(2)
    print("Ingest", len(files), size, sum(f.get("pages", 0) for f in files),
          round(time.monotonic() - started, 2), [f["name"] for f in files if f["status"] != "ready"][:5])
    assert len(files) == 500 and all(f["status"] == "ready" for f in files)


def submit(n):
    names = list(json.loads((HOME / "truth.json").read_text()))[:n]
    body = dict(mode="review", files=names, synthesis=True, goal=GOAL)
    res = requests.post(BASE + "desk/jobs", json=body, timeout=60)
    res.raise_for_status()
    jid = res.json()["id"]
    print("Starting", n, jid, flush=True)
    (HOME / f"latest-{n}").write_text(jid)
    return jid


def wait_for_review(jid):
    path = "desk/jobs/" + jid
    for _ in range(2400):
        summary = next(j for j in get("desk")["jobs"] if j["id"] == jid)
        if summary["status"] in ("failed", "stopped"):
            raise RuntimeError(summary.get("error") or summary["status"])
        if summary["status"] == "finished":
            guide = get(path + "/guide")
            if guide["status"] == "ready":
                return
            if guide["status"] == "failed":
                raise RuntimeError("Guide failed")
        time.sleep(2)
    raise TimeoutError(jid)


def run():
    for n in (300, 400, 500):
        jid = submit(n)
        wait_for_review(jid)
        print("Finished", n, jid, flush=True)
        evaluate(jid)


def evaluate(jid):
    from sabha.desk_review import numbers
    path = "desk/jobs/" + jid
    d = get(path)
    job = d["job"]
    truth = json.loads((HOME / "truth.json").read_text())
    files = {e["name"]: e for e in get("drive")["files"]}
    rows = d["sources"]
    expected = {r["id"]: truth[r["name"]] for r in rows if truth[r["name"]].get("held")}
    assert len(rows) == len(job["files"]) and {r["name"] for r in rows} == set(job["files"])
    matches = failures = late = 0
    for row in rows:
        pages = json.loads(Path(files[row["name"]]["text_path"]).read_text("utf-8"))
        for ev in row.get("evidence", []):
            if ev["quote"] in " ".join(pages[ev["page"] - 1]["text"].split()):
                matches += 1
            else:
                failures += 1
        if row["id"] in expected and any(expected[row["id"]]["text"] in e["quote"] for e in row["evidence"]):
            late += 1
    response = requests.get(BASE + path + "/export", timeout=120)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert not archive.testzip()
        assert len(json.loads(archive.read("out/sources.json"))) == len(rows)
        assert "review-log.csv" in archive.namelist()
        points = json.loads(archive.read("out/observations.json")) if "out/observations.json" in archive.namelist() else []
    hits, wrong_ids, inexact = set(), set(), []
    for p in points:
        for key in p["sources"]:
            if key not in expected:
                wrong_ids.add(key)
                continue
            e = expected[key]
            text = p["text"]
            day, month = e["date"].split()
            if (e["case"] in text and str(e["amount"]) in numbers(text) and
                    (e["date"] in text or f"{month} {day}" in text) and "hold" in text.lower()):
                hits.add(key)
            else:
                inexact.append(text)
    calls = [json.loads(line) for line in (HOME / "exchanges" / "desk" / (jid + ".jsonl")).read_text().splitlines()]
    batches = [x for x in calls if x["step"] == "review-batch"]
    picks = [int(x["output"].strip()) for x in batches if x["output"].strip().isdigit()]
    raw_hits = len(set(picks) & set(expected))
    guide = get(path + "/guide")
    stats = dict(id=jid, size=len(rows), pages=sum(r.get("pages", 0) for r in rows),
                 seconds=round(job["ended"] - job["started"], 2), matched=matches, mismatches=failures,
                 indexed_holds=late, expected=len(expected), exact_hits=len(hits), off_target=len(wrong_ids),
                 missing_ids=sorted(set(expected)-hits), guide=guide.get("total"),
                 raw_id_hits=raw_hits, raw_id_answers=len(picks), reader_calls=len(batches), lead_calls=len(calls)-len(batches),
                 errors=sum(bool(x.get("error")) for x in calls), stats=job["stats"])
    print(json.dumps(stats), flush=True)
    print("Sample", str(points[:2])[:240], flush=True)
    (HOME / (jid + "-metrics.json")).write_text(json.dumps(stats, indent=2))
    return stats


def challenge(seed=199, focused=False):
    """Measure the lead independently on zero, one and multiple holds per group."""
    truth = json.loads((HOME / "truth.json").read_text())
    from sabha.desk_review import extract
    available = {f["name"]: f for f in get("drive")["files"]}
    rng = random.Random(seed)
    active = [name for name, t in truth.items() if t.get("held")]
    clear = [name for name, t in truth.items() if t and not t["held"]]
    rng.shuffle(active)
    rng.shuffle(clear)
    outcomes = []
    for n in [0, 2, 3, 1, 3, 2, 1, 0, 1, 2, 0, 3]:
        files = [active.pop() for _ in range(n)] + [clear.pop() for _ in range(10 - n)]
        rng.shuffle(files)
        context, expected = [], []
        for name in files:
            t = truth[name]
            if focused:
                top = extract(available[name], "current payment hold")
                context.append(top["evidence"][0]["quote"])
            else:
                pages = json.loads(Path(available[name]["text_path"]).read_text())
                context.append(" ".join(pages[0]["text"].split())[:125] + " ... " +
                               " ".join(pages[-1]["text"].split())[-175:])
            if t["held"]:
                expected.append(t["case"])
        prompt = ("Return only a JSON array of exact case IDs for ALL current payment holds. "
                  "Exclude cleared cases and historical entries. Return [] if none.\n" + "\n".join(context))
        r = requests.post("http://127.0.0.1:8791/v1/chat/completions", timeout=100,
                          json=dict(model="deep", max_tokens=96, messages=[dict(role="user", content=prompt)]))
        r.raise_for_status()
        reply = r.json()["choices"][0]["message"]["content"]
        try:
            selected = json.loads(reply[reply.index("["):reply.rindex("]") + 1])
            correct = sorted(selected) == sorted(expected)
        except (ValueError, TypeError):
            correct = False
        outcomes.append(dict(expected=expected, output=reply, correct=correct))
        print(n, correct, reply[:90].replace("\n", " "), flush=True)
    (HOME / f"challenge-{seed}-{focused}.json").write_text(json.dumps(outcomes))
    print("Exact sets", sum(row["correct"] for row in outcomes), "/", len(outcomes))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["upload", "run", "evaluate", "challenge"])
    parser.add_argument("--job")
    args = parser.parse_args()
    if args.stage == "upload":
        upload()
    elif args.stage == "run":
        run()
    elif args.stage == "evaluate":
        if not args.job:
            parser.error("Supply --job to evaluate")
        evaluate(args.job)
    else:
        challenge()
        challenge(focused=True)
        challenge(6471, focused=True)
