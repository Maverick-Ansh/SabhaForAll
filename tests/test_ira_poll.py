"""Page watches (sabha/ira_poll.py) against a local page that changes on command. No network, no model.

Run: python tests/test_ira_poll.py
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import tempfile
import time
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sabha.ira_poll import focus, normalise, summarise  # noqa: E402
from sabha.ira_tools import execute_ira_tool  # noqa: E402
from sabha.server import Config, Hub, create_app  # noqa: E402

PAGE = {"body": "<html><title>Shop</title><body><h1>RTX 5090</h1><p>Price: 2,49,999.</p><p>Sold out.</p>"
                "<p>Updated 10:41:07 pm</p></body></html>", "status": 200, "hits": 0, "304s": 0}


async def page(request):
    PAGE["hits"] += 1
    if PAGE["status"] != 200:
        return web.Response(status=PAGE["status"], headers={"Retry-After": "1"})
    tag = '"' + hashlib.md5(PAGE["body"].encode()).hexdigest() + '"'
    if request.headers.get("If-None-Match") == tag:
        PAGE["304s"] += 1
        return web.Response(status=304)
    return web.Response(text=PAGE["body"], content_type="text/html", headers={"ETag": tag})


def test_pure() -> None:
    assert normalise("Updated 10:41:07 pm  and   5 minutes ago") == normalise("Updated 9:02:55 am and 7 minutes ago")
    region, present = focus("a b c In stock now d e", "in stock")
    assert present and "In stock" in region
    assert focus("nothing here", "in stock") == ("", False)
    assert focus("price 123 and 456", "/\\d{3}/")[1]
    assert focus("x", "/[bad/")[1] is False  # a broken regex is taken literally, never crashes
    s = summarise("Price: 2,49,999. Sold out.", "Price: 2,29,999. In stock.")
    assert "+ Price: 2,29,999." in s and "- Price: 2,49,999." in s, s
    print("PASS  normalise masks clocks; focus finds keyword/regex windows; summary shows +/- lines")


async def scenario() -> None:
    site = web.Application()
    site.router.add_get("/item", page)
    with tempfile.TemporaryDirectory(prefix="sabha_poll_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        rings: list[dict] = []

        async def fake_ring(**kw):
            rings.append(kw)

        hub.ira.ring_owner = fake_ring
        events: list[dict] = []
        real_emit = hub.bus.emit
        hub.bus.emit = lambda t, d=None, **k: (events.append({"type": t, **(d or {})}), real_emit(t, d, **k))[1]
        try:
            async with TestServer(site) as ss, TestClient(TestServer(create_app(hub))) as cli:
                url = str(ss.make_url("/item"))
                pp = hub.ira.polls

                # validation
                for bad in ({"url": "ftp://x"}, {"url": url, "notify_on": "appear"}, {"url": url, "notify_on": "sometimes"}):
                    r = await cli.post("/api/ira/polls", json=bad)
                    assert r.status == 400, (bad, r.status)
                r = await cli.post("/api/ira/polls", json={"url": url, "every_s": 5})
                p = await r.json()
                assert r.status == 201 and p["every_s"] == 30, p  # floor of 30 s
                assert "text" not in p and "etag" not in p

                # baseline, then an unchanged page is a 304 (no body, no hashing)
                out = await (await cli.post(f"/api/ira/polls/{p['id']}/check")).json()
                assert out["changed"] is False and out["status"] == 200
                out = await (await cli.post(f"/api/ira/polls/{p['id']}/check")).json()
                assert out["status"] == 304 and PAGE["304s"] == 1
                print("PASS  baseline, then unchanged checks cost a 304")

                # a ticking clock is not a change
                PAGE["body"] = PAGE["body"].replace("10:41:07 pm", "10:43:12 pm")
                out = await (await cli.post(f"/api/ira/polls/{p['id']}/check")).json()
                assert out["status"] == 200 and out["changed"] is False, out
                print("PASS  a page whose clock ticks is not reported as changed")

                # a real change: summary, bus event, chat line, ring
                PAGE["body"] = PAGE["body"].replace("2,49,999", "2,29,999")
                out = await (await cli.post(f"/api/ira/polls/{p['id']}/check")).json()
                assert out["changed"] and out["alert"] and "2,29,999" in out["summary"], out
                assert any(e["type"] == "ira.poll.changed" for e in events)
                assert "Page watch" in hub.ira.chat[-1]["text"] and len(rings) == 1
                # a second change within 5 min is recorded but does not ring again
                PAGE["body"] = PAGE["body"].replace("2,29,999", "2,19,999")
                out = await (await cli.post(f"/api/ira/polls/{p['id']}/check")).json()
                assert out["changed"] and len(rings) == 1 and pp.get(p["id"])["changes"] == 2
                print("PASS  a real change alerts once (summary, event, chat); repeats inside 5 min do not ring")

                # appear / disappear on a focused match
                r = await cli.post("/api/ira/polls", json={"url": url, "match": "In stock", "notify_on": "appear", "label": "5090 stock"})
                q = await r.json()
                await cli.post(f"/api/ira/polls/{q['id']}/check")
                assert pp.get(q["id"])["present"] is False
                PAGE["body"] = PAGE["body"].replace("Sold out.", "In stock.")
                out = await (await cli.post(f"/api/ira/polls/{q['id']}/check")).json()
                assert out["changed"] and out["present"] and out["alert"], out
                PAGE["body"] = PAGE["body"].replace("Price: 2,19,999", "Price: 2,09,999")
                out = await (await cli.post(f"/api/ira/polls/{q['id']}/check")).json()
                assert not out.get("alert"), "a change near the match is not an 'appear' once it is already there"
                print("PASS  notify_on=appear fires when the match shows up, not on later edits")

                # errors back off and honour Retry-After; recovery resets
                PAGE["status"] = 503
                t0 = time.time()
                out = await pp.poll(pp.get(p["id"]))
                assert out["status"] == "error" and pp.get(p["id"])["next_ts"] >= t0 + 60, pp.get(p["id"])
                PAGE["status"] = 200
                out = await pp.poll(pp.get(p["id"]))
                assert out["status"] in (200, 304) and pp.get(p["id"])["errors"] == 0
                print("PASS  server errors back off exponentially; recovery resets")

                # pause, list, delete; persisted across a reload
                await cli.post(f"/api/ira/polls/{q['id']}/pause")
                lst = (await (await cli.get("/api/ira/polls")).json())["polls"]
                assert {x["id"]: x["status"] for x in lst}[q["id"]] == "paused"
                from sabha.ira_poll import PagePoller
                assert set(PagePoller(hub.ira).polls) == {p["id"], q["id"]}
                assert (await cli.delete(f"/api/ira/polls/{q['id']}")).status == 200
                print("PASS  pause, list, delete, and watches survive a restart")

                # the scheduler polls on its own
                pp.start()
                hits = PAGE["hits"]
                pp.get(p["id"])["next_ts"] = 0
                pp._wake.set()
                for _ in range(40):
                    await asyncio.sleep(0.05)
                    if PAGE["hits"] > hits:
                        break
                assert PAGE["hits"] > hits, "the background loop checked the due watch"
                print("PASS  background loop checks due watches")

                # Ira's tool sets one up and reports the first check
                txt, tr = await execute_ira_tool(hub.ira, "watch_page", {"url": url, "match": "In stock", "notify_on": "disappear"})
                assert tr.get("ok", True) and "found the match" in tr["summary"], (txt, tr)
                print("PASS  watch_page tool creates a watch and reports the first check")
        finally:
            await hub.close()


if __name__ == "__main__":
    test_pure()
    asyncio.run(scenario())
    print("ALL PAGE WATCH TESTS PASSED")
