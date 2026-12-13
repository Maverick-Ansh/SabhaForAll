"""Validate the dedicated Colab Desk benchmark and reconcile all 20 workbooks."""
import argparse
import io
import json
import os
import zipfile
from pathlib import Path

import openpyxl
import requests


def reconcile():
    from sabha import desktools

    cat = desktools.catalog()

    def union(sheet):
        tables = [t for t in cat["tables"] if t["sheet"] == sheet]
        assert len(tables) == 20, f"Expected 20 {sheet} sheets"
        return " UNION ALL ".join('SELECT * FROM "' + t["name"] + '"' for t in tables)

    query = f"""
        WITH invoices AS (SELECT DISTINCT * FROM ({union("Invoices")})),
        payments AS ({union("Payments")}), exceptions AS ({union("Exceptions")}),
        unpaid AS (SELECT i.* FROM invoices i ANTI JOIN payments p USING (branch, invoice_id))
        SELECT u.branch, count(*) AS unpaid_count, sum(u.amount) AS outstanding,
               count(*) FILTER (WHERE u.owner IS NULL) AS unassigned,
               count(*) FILTER (WHERE e.invoice_id IS NULL OR u.amount != e.amount) AS mismatches
        FROM unpaid u LEFT JOIN exceptions e USING (branch, invoice_id)
        GROUP BY u.branch ORDER BY u.branch
    """
    result = desktools.run_sql(query)
    assert len(result["rows"]) == 20
    assert all(row[1:] == [500, 174750, 5, 0] for row in result["rows"])
    out = "/content/reconciliation.xlsx"
    assert desktools.main(["sql", query, "--out", out]) == 0
    book = openpyxl.load_workbook(out, read_only=True)
    assert book.active.max_row == 21
    book.close()
    print("Reconciled 10,000 unpaid invoices totaling 3,495,000. No mismatches.")


def validate(job):
    base = "http://127.0.0.1:8787/api/"
    response = requests.get(base + "desk/jobs/" + job + "/export", timeout=90)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        rows = json.loads(archive.read("out/sources.json"))
        assert len(rows) == 200 and all(not row.get("error") for row in rows)
        book = openpyxl.load_workbook(io.BytesIO(archive.read("out/review.xlsx")), read_only=True)
        sheets = list(book["Sheet checks"].values)[1:]
        book.close()
        totals = [sum(row[i] for row in sheets) for i in (3, 4, 5)]
        assert len(sheets) == 60 and totals == [400020, 20, 4020], totals
        print("Rows, repeated rows, missing cells", totals)
        points = json.loads(archive.read("out/observations.json"))
        assert points and all(1 <= i <= len(rows) for p in points for i in p["sources"])
        print("Agent observations", len(points))
    files = {e["name"]: e for e in requests.get(base + "drive", timeout=30).json()["files"]}
    matches = 0
    for row in rows:
        if row.get("audits"):
            continue
        pages = json.loads(Path(files[row["name"]]["text_path"]).read_text("utf-8"))
        for ev in row["evidence"]:
            assert ev["quote"] in " ".join(pages[ev["page"] - 1]["text"].split())
            matches += 1
    print("Matching document excerpts", matches)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("job", help="Completed benchmark review with model comparison enabled")
    args = parser.parse_args()
    os.environ["SABHA_DRIVE"] = "/content/desk-benchmark/drive"
    reconcile()
    validate(args.job)
