"""Generate 200 synthetic and public Desk inputs in Colab. Use a dedicated benchmark hub."""
import io
import time
import uuid
from pathlib import Path

import requests
import xlsxwriter

URL = "http://127.0.0.1:8787/api/drive"


def upload(name, data):
    uid = uuid.uuid4().hex
    for offset in range(0, len(data), 4 * 2**20):
        res = requests.post(URL + "/upload", params=dict(name=name, upload=uid, total=len(data), offset=offset),
                            data=data[offset:offset + 4 * 2**20], timeout=120)
        res.raise_for_status()


def workbook(branch):
    buf = io.BytesIO()
    with xlsxwriter.Workbook(buf, {"constant_memory": True}) as book:
        for title, n in (("Invoices", 10000), ("Payments", 9500), ("Exceptions", 500)):
            sheet = book.add_worksheet(title)
            sheet.write_row(0, 0, ["invoice_id", "branch", "amount", "owner"])
            sheet.freeze_panes(1, 0)
            for row in range(1, n + 1):
                i = row + (9500 if title == "Exceptions" else 0)
                record = [i, branch, 100 + i % 500, "Operations" if i % 100 else None]
                sheet.write_row(row, 0, record)
            if title == "Invoices":
                sheet.write_row(n + 1, 0, record)
    return buf.getvalue()


def main():
    start = time.monotonic()
    for pdf in ["climate", "commission", "fcic"]:
        upload(pdf + ".pdf", Path("/content/" + pdf + ".pdf").read_bytes())
    for branch in range(1, 21):
        upload(f"branch_{branch:02d}.xlsx", workbook(branch))
    for i in range(177):
        branch = 1 + i % 20
        date = 1 + i % 28
        text = (f"Branch {branch} control memo {i}. Operations approved invoice reconciliation. "
                f"Payments are due by {date} June. Staff must escalate unpaid invoices within 5 days. "
                "Duplicate entries increase the risk of overpayment. The audit team must review missing owners.")
        upload(f"memo_{i:03d}.txt", text.encode())
    print("Uploads complete", time.monotonic() - start)
    for _ in range(600):
        files = requests.get(URL, timeout=30).json()["files"]
        if all(f["status"] in {"ready", "failed"} for f in files):
            break
        time.sleep(2)
    print("Ingest seconds", time.monotonic() - start)
    print("Files", len(files), "Tables", sum(len(f.get("tables", [])) for f in files))
    print("Errors", [(f["name"], f["error"]) for f in files if f["status"] != "ready"][:5])
    assert len(files) == 200 and all(f["status"] == "ready" for f in files)


if __name__ == "__main__":
    main()

