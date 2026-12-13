"""Lets an Ollama server answer the requests Sabha writes for vLLM.

    python3 scripts/ollama_dialect.py LISTEN_PORT OLLAMA_PORT

Everything is passed through (streams too), with one change on the OpenAI chat and completion routes: vLLM's
thinking switch, chat_template_kwargs.enable_thinking, which Ollama ignores, becomes Ollama's
reasoning_effort ("none" switches thinking off). The hub, the crew, research jobs and dsh agents all send the
vLLM switch, so with this in front an Ollama role behaves like a vLLM one and nothing else has to know.
"""
import json
import sys

from aiohttp import ClientError, ClientSession, ClientTimeout, web

HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host", "content-encoding"}


def translate(body: dict) -> dict:
    if body.get("think") is False and "reasoning_effort" not in body:  # Ollama's native switch, sent to /v1
        body["reasoning_effort"] = "none"
    kw = body.pop("chat_template_kwargs", None)
    if isinstance(kw, dict) and "enable_thinking" in kw and "reasoning_effort" not in body:
        body["reasoning_effort"] = "none" if kw["enable_thinking"] is False else "medium"
    if body.get("reasoning_effort") in ("minimal", "off", "false"):
        body["reasoning_effort"] = "none"
    return body


def make_app(upstream: str) -> web.Application:
    async def start(app):
        app["http"] = ClientSession(timeout=ClientTimeout(total=None, sock_connect=10))

    async def stop(app):
        await app["http"].close()

    async def relay(request: web.Request) -> web.StreamResponse:
        data = await request.read()
        if request.method == "POST" and request.path in ("/v1/chat/completions", "/v1/completions") and data:
            try:
                data = json.dumps(translate(json.loads(data))).encode()
            except (ValueError, AttributeError):
                pass  # not JSON: Ollama answers it as it would
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP}
        try:
            up = await request.app["http"].request(request.method, upstream + request.path_qs, data=data or None,
                                                   headers=headers)
        except Exception as e:  # noqa: BLE001  (Ollama restarting: the supervisor sees the role as not up)
            return web.json_response({"error": {"message": f"model server not reachable: {e}"}}, status=502)
        out = web.StreamResponse(status=up.status, headers={k: v for k, v in up.headers.items() if k.lower() not in HOP})
        try:
            await out.prepare(request)
            async for chunk in up.content.iter_any():
                await out.write(chunk)
            await out.write_eof()
        except (ConnectionError, RuntimeError, ClientError):
            pass  # the caller went away mid-answer (a status poll that timed out): nothing left to send
        finally:
            up.release()
        return out

    app = web.Application(client_max_size=256 * 1024 * 1024)
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    app.router.add_route("*", "/{tail:.*}", relay)
    return app


if __name__ == "__main__":
    listen, target = int(sys.argv[1]), int(sys.argv[2])
    web.run_app(make_app(f"http://127.0.0.1:{target}"), host="127.0.0.1", port=listen, print=None, access_log=None)
