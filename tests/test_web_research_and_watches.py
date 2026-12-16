"""Tests for SOTA Web Search (JSON-LD price extraction, URL normalization, offer merging),
Iterative Deep Web Research (/api/web-research), and Ira Autonomous Adaptive-Polling Watches (/api/ira/watches).

Run: python tests/test_web_research_and_watches.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sabha import webtools  # noqa: E402
from sabha.web_research import detect_mode, detect_region, merge_offers  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def req(base: str, method: str, path: str, body=None):
    r = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    with urllib.request.urlopen(r, timeout=60) as resp:
        return json.loads(resp.read() or b"{}")


def unit_tests() -> None:
    # 1) Price parser
    check("parse_price: INR ₹", webtools.parse_price("₹24,990") == (24990.0, "INR"))
    check("parse_price: Rs Indian commas", webtools.parse_price("Rs. 1,49,900") == (149900.0, "INR"))
    check("parse_price: USD", webtools.parse_price("$249.99") == (249.99, "USD"))
    check("parse_price: EUR", webtools.parse_price("€199.50") == (199.5, "EUR"))

    # 2) URL normalization strips tracking params
    u = webtools.normalize_url("https://www.amazon.in/dp/B09XS7JWHH/?utm_source=google&ref=sr_1&tag=aff-21&th=1")
    check("normalize_url: strips trackers, keeps th=1", "utm_source" not in u and "tag=" not in u and "th=1" in u, u)

    # 3) JSON-LD schema.org Product/Offer extraction BEFORE stripping scripts
    html_ld = """<!doctype html><html><head><title>Sony WH-1000XM5</title>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"Product","name":"Sony WH-1000XM5 Wireless Headphones",
     "aggregateRating":{"@type":"AggregateRating","ratingValue":4.6,"reviewCount":2341},
     "offers":{"@type":"Offer","price":"21990","priceCurrency":"INR",
               "availability":"https://schema.org/InStock","seller":{"@type":"Organization","name":"Amazon India"}}}
    </script></head><body><h1>Sony WH-1000XM5</h1></body></html>"""
    st = webtools.extract_structured(html_ld, "https://www.amazon.in/dp/B09XS7JWHH")
    check("extract_structured: JSON-LD exact price, stock, merchant & rating",
          len(st["offers"]) == 1
          and st["offers"][0]["price"] == 21990.0
          and st["offers"][0]["currency"] == "INR"
          and st["offers"][0]["in_stock"] is True
          and st["offers"][0]["merchant"] == "Amazon India"
          and st["offers"][0]["verified_via"] == "json_ld",
          str(st))

    # 4) OpenGraph fallback when JSON-LD absent
    html_og = """<html><head>
    <meta property="og:title" content="MacBook Air M4 16GB"/>
    <meta property="product:price:amount" content="99900"/>
    <meta property="product:price:currency" content="INR"/>
    <meta property="product:availability" content="oos"/>
    </head><body></body></html>"""
    st2 = webtools.extract_structured(html_og, "https://www.croma.com/macbook")
    check("extract_structured: OpenGraph fallback",
          len(st2["offers"]) == 1 and st2["offers"][0]["price"] == 99900.0 and st2["offers"][0]["verified_via"] == "meta_og",
          str(st2))

    # 5) Mode & region detection + offer dedup/ranking
    check("detect_mode: shopping", detect_mode("best price for Sony WH-1000XM5 under ₹22,000") == "shopping")
    check("detect_mode: tech", detect_mode("open source latent world model benchmark 2026") == "tech")
    check("detect_region: India", detect_region("cheapest MacBook Air on Flipkart India") == "in")
    merged = merge_offers([
        {"merchant": "amazon.in", "price": 21990.0, "currency": "INR", "in_stock": True, "verified_via": "page_text"},
        {"merchant": "amazon.in", "price": 21990.0, "currency": "INR", "in_stock": True, "verified_via": "json_ld"},
        {"merchant": "flipkart.com", "price": 24499.0, "currency": "INR", "in_stock": True, "verified_via": "json_ld"},
    ])
    check("merge_offers: deduplicates and prefers json_ld, sorted lowest first",
          len(merged) == 2 and merged[0]["merchant"] == "amazon.in" and merged[0]["verified_via"] == "json_ld",
          str(merged))

    # 6) Cloud mirror & cloud-only delete (never resurrects zombie entry)
    from types import SimpleNamespace
    from sabha.web_research import WebResearchManager
    tmp_dir = tempfile.mkdtemp(prefix="sabha-wr-cloud-")
    deleted_calls, mirrored_calls = [], []
    fake_sync = SimpleNamespace(
        token=lambda: "hf_dummy",
        status=lambda: {"linked": True, "repo": "user/sabha-drive", "has_token": True},
        mirror_later=lambda items, msg: mirrored_calls.append((set(items.keys()), msg)),
        delete_paths_later=lambda paths, extra_adds=None, message="": deleted_calls.append((list(paths), set((extra_adds or {}).keys()))),
    )
    fake_hub = SimpleNamespace(cfg=SimpleNamespace(data_dir=tmp_dir, demo=False), drive=SimpleNamespace(sync=fake_sync))
    mgr = WebResearchManager(fake_hub)
    rec = {"id": "wr_cloud1", "query": "Test cloud search", "mode": "shopping", "depth": "deep", "created_ts": 1000, "offers": [], "sources": [], "report": "ok", "stats": {}}
    mgr._save(rec)
    mgr.runs[rec["id"]] = rec
    mgr._cloud_mirror(rec)
    check("web_research cloud mirror: uploads run + index.json",
          len(mirrored_calls) == 1 and "web_research/wr_cloud1.json" in mirrored_calls[0][0] and "web_research/index.json" in mirrored_calls[0][0],
          str(mirrored_calls))
    # Simulate cloud-only run (not in local self.runs)
    mgr._remote["wr_cloud_only"] = {"id": "wr_cloud_only", "query": "Remote only", "mode": "tech", "created_ts": 2000}
    listed = mgr.list()
    check("web_research list: merges local + cloud-only runs",
          any(r["id"] == "wr_cloud_only" and r["in_cloud"] and not r["on_box"] for r in listed),
          str(listed))
    mgr.delete("wr_cloud_only")
    check("web_research delete: removes cloud-only entry & calls delete_paths_later",
          "wr_cloud_only" not in mgr._remote and len(deleted_calls) == 1 and "web_research/wr_cloud_only.json" in deleted_calls[0][0],
          str(deleted_calls))


def e2e_hub_tests() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tempfile.mkdtemp(prefix="sabha-webresearch-e2e-")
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
                urllib.request.urlopen(base + "/api/web-research", timeout=2)
                break
            except Exception:
                time.sleep(0.4)

        # 1) Direct SOTA Web Research API (shopping mode)
        wr = req(base, "POST", "/api/web-research", {"query": "Best price for Sony WH-1000XM5 in India", "depth": "deep"})
        check("web-research: shopping run returns offers, sources & markdown table",
              wr["id"].startswith("wr_") and wr["mode"] == "shopping" and len(wr["offers"]) >= 2 and "|" in wr["report"],
              str(wr.get("stats")))
        listed = req(base, "GET", "/api/web-research")["runs"]
        check("web-research: persisted in GET /api/web-research", any(r["id"] == wr["id"] for r in listed))
        synced = req(base, "POST", "/api/web-research/sync", {})
        check("web-research: POST /api/web-research/sync returns runs & cloud",
              isinstance(synced.get("runs"), list) and isinstance(synced.get("cloud"), dict))
        with urllib.request.urlopen(base + f"/api/web-research/{wr['id']}/export.md?download=1", timeout=10) as r_md:
            md_txt = r_md.read().decode("utf-8")
            cd = r_md.headers.get("Content-Disposition", "")
        check("web-research: export.md serves markdown attachment",
              "attachment" in cd and wr["query"][:15] in md_txt, f"cd={cd}")
        arch = req(base, "GET", "/api/archive")
        check("archive: includes saved web_research runs",
              any(r["id"] == wr["id"] for r in (arch.get("web_research") or [])))
        # Create a 2nd run and delete it cleanly (must vanish from list & archive)
        wr_del = req(base, "POST", "/api/web-research", {"query": "Disposable test query", "depth": "quick"})
        req(base, "DELETE", f"/api/web-research/{wr_del['id']}")
        listed_after = req(base, "GET", "/api/web-research")["runs"]
        check("web-research: DELETE removes run cleanly",
              not any(r["id"] == wr_del["id"] for r in listed_after))

        # 2) Ira Autonomous Watch: target NOT yet hit -> agent decides next_check_in_min & stays scheduled (no spam!)
        w1 = req(base, "POST", "/api/ira/watches", {
            "goal": "Watch Sony WH-1000XM5 price in India under ₹15,000",
            "mode": "shopping",
        })
        check("watch: created with auto-parsed target_price=15000 INR & recur=adaptive",
              w1["kind"] == "watch" and w1["recur"] == "adaptive" and w1["watch"]["target_price"] == 15000.0 and w1["watch"]["currency"] == "INR",
              str(w1.get("watch")))

        # Wait for baseline poll to finish
        for _ in range(30):
            ws = req(base, "GET", "/api/ira/watches")["watches"]
            cur = next((x for x in ws if x["id"] == w1["id"]), None)
            if cur and cur["watch"]["polls"] >= 1:
                break
            time.sleep(0.5)
        check("watch baseline: agent polled, recorded history & self-scheduled next check",
              cur is not None
              and cur["watch"]["polls"] == 1
              and cur["status"] == "scheduled"
              and cur["run_at"] > time.time() + 60
              and cur["watch"]["best_price"] == 21990.0
              and cur["watch"]["last_decision"]["notify"] is False,
              str(cur.get("watch") if cur else None))

        # Trigger immediate 2nd poll -> stable price -> agent backs off interval automatically
        req(base, "POST", f"/api/ira/watches/{w1['id']}/poll")
        for _ in range(30):
            ws = req(base, "GET", "/api/ira/watches")["watches"]
            cur2 = next((x for x in ws if x["id"] == w1["id"]), None)
            if cur2 and cur2["watch"]["polls"] >= 2:
                break
            time.sleep(0.5)
        check("watch poll #2: adaptive backoff increased interval on stable price",
              cur2 is not None
              and cur2["watch"]["polls"] == 2
              and cur2["watch"]["last_decision"]["next_check_in_min"] > cur["watch"]["last_decision"]["next_check_in_min"],
              str((cur2["watch"]["last_decision"], cur["watch"]["last_decision"]) if cur2 else None))

        # 3) Ira Autonomous Watch: target HIT (21,990 <= 22,500) -> notify=True, achieved=True, status=done!
        w2 = req(base, "POST", "/api/ira/watches", {
            "goal": "Watch Sony WH-1000XM5 price in India under ₹22,500",
        })
        for _ in range(30):
            ws = req(base, "GET", "/api/ira/watches")["watches"]
            hit = next((x for x in ws if x["id"] == w2["id"]), None)
            if hit and hit["watch"]["polls"] >= 1:
                break
            time.sleep(0.5)
        check("watch target hit: triggers alert, escalates & marks achieved",
              hit is not None
              and hit["watch"]["last_decision"]["notify"] is True
              and hit["watch"]["last_decision"]["achieved"] is True
              and hit["status"] == "done",
              str(hit.get("watch", {}).get("last_decision") if hit else None))

        # 4) Ira brain_dump naturally routes "watch / price drop" into a watch task
        dump = req(base, "POST", "/api/ira/dump", {"text": "watch MacBook Air M4 price drop under ₹95000"})
        dtasks = dump.get("tasks") or []
        check("ira brain_dump: routes watch intent to kind=watch & recur=adaptive",
              len(dtasks) >= 1 and dtasks[0]["kind"] == "watch" and dtasks[0]["recur"] == "adaptive" and dtasks[0]["watch"]["target_price"] == 95000.0,
              str(dtasks))
    finally:
        hub.terminate()
        try:
            hub.wait(10)
        except Exception:
            hub.kill()


def main() -> int:
    unit_tests()
    e2e_hub_tests()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
