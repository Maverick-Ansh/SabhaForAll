"""Loopback-only model endpoint for Desk on a Colab T4 or L4. Run on the same VM as Sabha."""
import asyncio
import json
import time

import torch
from aiohttp import web
from transformers import AutoModelForCausalLM, AutoTokenizer

LARGE = torch.cuda.get_device_properties(0).total_memory >= 21 * 2**30
REPOS = {"reader": "Qwen/Qwen2.5-1.5B-Instruct", "deep": "Qwen/Qwen2.5-7B-Instruct" if LARGE else "Qwen/Qwen2.5-3B-Instruct"}


def load():
    pool = {}
    for name, repo in REPOS.items():
        tok = AutoTokenizer.from_pretrained(repo)
        model = AutoModelForCausalLM.from_pretrained(repo, dtype=torch.float16, device_map={"": 0},
                                                    use_safetensors=True).eval()
        pool[name] = (tok, model)
        print(name, repo, "allocated MiB", torch.cuda.memory_allocated() // 2**20, flush=True)
    return pool


@torch.inference_mode()
def respond(pool, body):
    tokenizer, model = pool[body["model"]]
    prompt = tokenizer.apply_chat_template(body["messages"], tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(prompt, return_tensors="pt").to("cuda")
    n = inputs.input_ids.shape[1]
    if n > 8192:
        raise ValueError("Desk model context exceeds 8192 input tokens")
    start = time.monotonic()
    result = model.generate(**inputs, do_sample=False, max_new_tokens=min(320, int(body.get("max_tokens", 256))),
                            pad_token_id=tokenizer.eos_token_id)
    tokens = result[0, n:]
    answer = tokenizer.decode(tokens, skip_special_tokens=True)
    usage = dict(prompt_tokens=n, completion_tokens=len(tokens), total_tokens=n + len(tokens))
    print(body["model"], usage, round(time.monotonic() - start, 2), "seconds", flush=True)
    return answer, usage


def create_app(pool):
    gate = asyncio.Lock()

    async def models(request):
        return web.json_response({"data": [{"id": name, "repo": REPOS[name]} for name in pool]})

    async def chat(request):
        body = await request.json()
        if body.get("model") not in pool or not isinstance(body.get("messages"), list):
            raise web.HTTPBadRequest(text="Expected a registered model and messages")
        try:
            async with gate:
                answer, usage = await asyncio.to_thread(respond, pool, body)
        except (KeyError, ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text=str(exc))
        message = {"role": "assistant", "content": answer}
        key = "delta" if body.get("stream") else "message"
        data = {"choices": [{"index": 0, key: message, "finish_reason": "stop"}], "usage": usage}
        if body.get("stream"):
            return web.Response(text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n",
                                content_type="text/event-stream")
        return web.json_response(data)

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)
    return app


if __name__ == "__main__":
    web.run_app(create_app(load()), host="127.0.0.1", port=8791)

