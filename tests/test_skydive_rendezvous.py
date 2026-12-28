"""Rendezvous against a fake ntfy server: the hub publishes its sealed origin, the laptop's watcher finds it."""

from __future__ import annotations

import asyncio
import json
import time

from aiohttp import web

from sabha.skydive import protocol, rendezvous

KEY = protocol.parse_key(protocol.new_key())


class FakeNtfy:
    """POST /<topic> stores a message; GET /<topic>/json?since=<id|duration> streams stored + new ones as JSON lines."""

    def __init__(self):
        self.messages: list[dict] = []
        self.new = asyncio.Condition()
        self.posts = 0
        self.limit_next = 0
        self.gets: list[str] = []
        self.drop_streams = False

    async def post(self, request):
        self.posts += 1
        if self.limit_next:
            self.limit_next -= 1
            return web.Response(status=429, headers={"Retry-After": "1"})
        body = await request.text()
        assert len(body.encode()) <= 4096, "ntfy refuses messages over 4 KiB"
        msg = {"id": f"m{len(self.messages) + 1}", "time": int(time.time()), "event": "message",
               "topic": request.match_info["topic"], "message": body}
        self.messages.append(msg)
        async with self.new:
            self.new.notify_all()
        return web.json_response(msg)

    async def stream(self, request):
        since = request.query.get("since", "")
        self.gets.append(since)
        resp = web.StreamResponse()
        await resp.prepare(request)
        start = 0
        for i, m in enumerate(self.messages):
            if m["id"] == since:
                start = i + 1
        sent = start
        await resp.write((json.dumps({"event": "open"}) + "\n").encode())
        while True:
            while sent < len(self.messages):
                await resp.write((json.dumps(self.messages[sent]) + "\n").encode())
                sent += 1
            if self.drop_streams:
                return resp
            async with self.new:
                try:
                    await asyncio.wait_for(self.new.wait(), 0.5)
                except asyncio.TimeoutError:
                    await resp.write((json.dumps({"event": "keepalive"}) + "\n").encode())

    async def __aenter__(self):
        app = web.Application()
        app.router.add_post("/{topic}", self.post)
        app.router.add_get("/{topic}/json", self.stream)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        await self.runner.shutdown()
        await self.runner.cleanup()


async def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met")


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


def test_publish_and_watch():
    async def main():
        async with FakeNtfy() as ntfy:
            got: list[dict] = []
            watcher = rendezvous.Watcher(KEY, got.append, server=ntfy.url)
            wtask = asyncio.create_task(watcher.run())
            pub = rendezvous.Publisher(KEY, "boot-a", server=ntfy.url, interval_s=60)
            assert not pub.set_url("http://box.example")  # only https origins are announced
            assert not pub.set_url("https://box.example/path")
            assert pub.set_url("https://box.example/")
            pub.start()
            await until(lambda: got)
            assert got[-1]["url"] == "https://box.example" and got[-1]["box"] == "boot-a"
            assert watcher.state == "listening" and ntfy.gets[0] == rendezvous.SINCE
            # The tunnel changes: the new origin goes out at once, not at the next interval.
            await asyncio.sleep(1.1)  # announcements carry whole-second timestamps; the newer must be later
            pub.set_url("https://box2.example")
            await until(lambda: got[-1]["url"] == "https://box2.example")
            assert rendezvous.fresh(got[-1])
            # Nobody without the key can read or forge one.
            assert ntfy.messages[-1]["message"].find("box2") == -1
            other = rendezvous.Watcher(protocol.parse_key(protocol.new_key()), lambda d: None)
            assert other.accept(json.dumps(ntfy.messages[-1])) is None
            await pub.stop()
            wtask.cancel()
            await asyncio.gather(wtask, return_exceptions=True)

    run(main())


def test_watcher_resumes_from_last_id_and_ignores_older():
    async def main():
        async with FakeNtfy() as ntfy:
            ntfy.drop_streams = True
            got: list[dict] = []
            watcher = rendezvous.Watcher(KEY, got.append, server=ntfy.url)
            now = time.time()
            ntfy.messages.append({"id": "m1", "event": "message", "message":
                                  protocol.seal_rendezvous(KEY, "https://new.example", box="b2", ts=now)})
            ntfy.messages.append({"id": "m2", "event": "message", "message":
                                  protocol.seal_rendezvous(KEY, "https://old.example", box="b1", ts=now - 60)})
            ntfy.messages.append({"id": "m3", "event": "message", "message": "garbage"})
            wtask = asyncio.create_task(watcher.run())
            await until(lambda: len(ntfy.gets) >= 2, timeout=8)
            assert ntfy.gets[1] == "m3"  # reconnects from where it stopped, not from 25 minutes ago
            assert [d["url"] for d in got] == ["https://new.example"]  # an older announcement never wins
            wtask.cancel()
            await asyncio.gather(wtask, return_exceptions=True)

    run(main())


def test_stale_announcements_are_refused():
    w = rendezvous.Watcher(KEY, lambda d: None)
    old = protocol.seal_rendezvous(KEY, "https://box.example", box="b", ts=time.time() - protocol.RENDEZVOUS_MAX_AGE_S - 5)
    assert w.accept(json.dumps({"event": "message", "id": "x", "message": old})) is None
    assert w.accept("{not json") is None
    assert w.accept(json.dumps({"event": "message", "message": "x" * (rendezvous.MAX_LINE + 1)})) is None
    assert not rendezvous.fresh({"ts": time.time() - protocol.RENDEZVOUS_MAX_AGE_S - 1})


def test_publisher_backs_off_on_rate_limit():
    async def main():
        async with FakeNtfy() as ntfy:
            import aiohttp

            pub = rendezvous.Publisher(KEY, "b", server=ntfy.url, interval_s=600)
            pub.set_url("https://box.example")
            ntfy.limit_next = 1
            async with aiohttp.ClientSession() as s:
                assert await pub.publish_once(s) == 1.0 and pub.last_error == "ntfy rate limit"
                assert await pub.publish_once(s) == 600 and pub.published == 1 and not pub.last_error
            pub.server = "http://127.0.0.1:9"  # nothing listens there
            async with aiohttp.ClientSession() as s:
                assert await pub.publish_once(s) == 30.0

    run(main())


def test_bare_origin():
    b = rendezvous.bare_origin
    assert b("https://a.trycloudflare.com") == "https://a.trycloudflare.com"
    assert b("https://A.example:8443/") == "https://a.example:8443"
    for bad in ("http://a.example", "https://u:p@a.example", "https://a.example/x", "https://a.example?q=1",
                "https://a.example#f", "ftp://a.example", "", "https://", "http://127.0.0.1:80"):
        assert b(bad) is None, bad
    assert b("http://127.0.0.1:8787", allow_http_loopback=True) == "http://127.0.0.1:8787"
    assert b("http://10.0.0.1:8787", allow_http_loopback=True) is None
