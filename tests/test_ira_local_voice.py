"""The local GPU voice (sabha/tts_kokoro.py) and its edge-tts fallback, with no network and no GPU.

A fake voice server stands in for Kokoro; edge-tts is patched. Checks:
  1. SABHA_TTS_URL set and the server up: the hub speaks with it, word timings drive the visemes,
     the rate becomes a speed, and the result is cached.
  2. Server down: the clause still speaks through edge-tts, and the dead server is parked for 30 s so
     later clauses do not wait on it again.
  3. No SABHA_TTS_URL: edge-tts only, the local server is never called.
  4. The voice mapping covers every companion's edge voice.
Run: python tests/test_ira_local_voice.py
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sabha.ira import IRA_AVATARS  # noqa: E402
from sabha.server import Config, Hub  # noqa: E402
from sabha.tts_kokoro import EDGE_TO_KOKORO, Gate, kokoro_voice  # noqa: E402

CALLS: list[dict] = []


async def fake_tts(request):
    b = await request.json()
    CALLS.append(b)
    words = [{"t": 100 + 300 * i, "d": 250, "text": w} for i, w in enumerate(b["text"].split())]
    return web.json_response({"audio_b64": base64.b64encode(b"ID3local").decode(), "mime": "audio/mpeg",
                              "words": words, "ms": 42, "voice": kokoro_voice(b["voice"])})


class FakeEdge:
    def __init__(self):
        self.calls = 0

    def __call__(self, *a, **k):
        self.calls += 1
        outer = self

        class S:
            async def stream(self):
                yield {"type": "audio", "data": b"edge-mp3"}
                yield {"type": "WordBoundary", "offset": 0, "duration": 2000000, "text": "Hello"}

        del outer
        return S()


async def scenario() -> None:
    app = web.Application()
    app.router.add_post("/tts", fake_tts)
    with tempfile.TemporaryDirectory(prefix="sabha_voice_", ignore_cleanup_errors=True) as td:
        hub = Hub(Config(data_dir=Path(td) / "hub", no_auth=True))
        ira = hub.ira
        edge = FakeEdge()
        try:
            async with TestServer(app) as ts:
                os.environ["SABHA_TTS_URL"] = str(ts.make_url("")).rstrip("/")
                with patch("edge_tts.Communicate", edge):
                    out = await ira.synthesize_speech_sync("[warm] Hello there friend", rate="+10%")
                    assert out["engine"] == "kokoro" and base64.b64decode(out["audio_b64"]) == b"ID3local", out
                    assert out["mime"] == "audio/mpeg"
                    assert [w["text"] for w in out["words"]] == ["Hello", "there", "friend"], out["words"]
                    assert out["visemes"] and out["emotions"][0]["emo"] == "warm"
                    assert abs(CALLS[-1]["speed"] - 1.10) < 1e-9 and CALLS[-1]["text"] == "Hello there friend"
                    assert CALLS[-1]["priority"] == 1
                    await ira.synthesize_speech_sync("The clause they wait on", priority=0)
                    assert CALLS[-1]["priority"] == 0
                    del CALLS[-1]
                    assert edge.calls == 0
                    again = await ira.synthesize_speech_sync("[focused] Hello there friend", rate="+10%")
                    assert len(CALLS) == 1 and again["emotions"][0]["emo"] == "focused", "cached audio, fresh acting cue"
                    print("PASS  local voice speaks with word timings; rate -> speed; cached")
            # the server is gone now
            with patch("edge_tts.Communicate", edge):
                t0 = time.perf_counter()
                out = await ira.synthesize_speech_sync("Hello after the outage")
                assert out.get("engine") != "kokoro" and base64.b64decode(out["audio_b64"]) == b"edge-mp3", out
                assert edge.calls == 1
                assert ira._tts_local_down_until > time.monotonic() + 25
                t1 = time.perf_counter()
                out = await ira.synthesize_speech_sync("Second clause while parked")
                assert edge.calls == 2 and time.perf_counter() - t1 < 0.5, "a parked voice adds no wait"
                assert t1 - t0 < 7, "a dead voice costs at most one short timeout"
                print("PASS  dead local voice falls back to edge-tts and is parked for 30 s")
            os.environ.pop("SABHA_TTS_URL", None)
            ira._tts_local_down_until = 0.0
            n = len(CALLS)
            with patch("edge_tts.Communicate", edge):
                out = await ira.synthesize_speech_sync("Plain edge voice please")
                assert len(CALLS) == n and edge.calls == 3 and out.get("engine") != "kokoro"
            print("PASS  without SABHA_TTS_URL only edge-tts is used")
        finally:
            os.environ.pop("SABHA_TTS_URL", None)
            await hub.close()

    for av in IRA_AVATARS:
        assert av["voice"] in EDGE_TO_KOKORO, av
    assert kokoro_voice("bf_emma") == "bf_emma" and kokoro_voice("nonsense") == "af_heart"
    print("PASS  every companion has a local voice")


async def gate_order() -> None:
    g, served = Gate(), []
    await g.acquire(1)  # a clause already on the GPU

    async def want(name, prio):
        await g.acquire(prio)
        served.append(name)
        await asyncio.sleep(0.01)
        g.release()

    tasks = {n: asyncio.create_task(want(n, p)) for n, p in [("late3", 3), ("next1", 1), ("first0", 0), ("gone", 0), ("mid2", 2)]}
    await asyncio.sleep(0.01)
    assert g.depth == 5
    tasks["gone"].cancel()  # the page moved on while waiting
    await asyncio.sleep(0.01)
    g.release()
    await asyncio.gather(*(t for n, t in tasks.items() if n != "gone"))
    assert served == ["first0", "next1", "mid2", "late3"], served
    assert not g.busy and g.depth == 0
    print("PASS  voice gate serves the waited-on clause first and skips abandoned ones")


def box_wiring() -> None:
    """The box supervisor points the hub at the GPU voice only when it is installed and wanted."""
    from sabha import box

    with tempfile.TemporaryDirectory(prefix="sabha_vllm_") as td:
        venv = Path(td)
        (venv / "bin").mkdir()
        (venv / "bin" / "python").write_text("")
        saved = {k: os.environ.get(k) for k in ("SABHA_VLLM_DIR", "SABHA_GPU_VOICE", "SABHA_TTS_URL", "SABHA_BOX_MODE")}
        try:
            os.environ["SABHA_VLLM_DIR"] = str(venv)
            for k in ("SABHA_GPU_VOICE", "SABHA_TTS_URL", "SABHA_BOX_MODE"):
                os.environ.pop(k, None)
            with patch.object(box, "DATA", str(venv / "nodata")):
                assert box.gpu_voice_python() == "", "no kokoro in the venv: no GPU voice"
                (venv / "lib" / "python3.12" / "site-packages" / "kokoro").mkdir(parents=True)
                assert box.gpu_voice_python() == str(venv / "bin" / "python")
                os.environ["SABHA_GPU_VOICE"] = "0"
                assert box.gpu_voice_python() == "", "SABHA_GPU_VOICE=0 opts out"
                os.environ.pop("SABHA_GPU_VOICE")
                with patch.object(box, "box_mode", lambda: "worker"):
                    assert box.gpu_voice_python() == "", "worker boxes serve models, not voices"
                starts: list[float] = []
                with patch.object(box, "find", lambda m: 0), patch.object(box, "spawn", lambda args, log, **k: starts and 0):
                    for _ in range(5):
                        box.ensure_gpu_voice(starts)
                    assert len(starts) == 1, "one start, then at least 2 min before a retry"
                    starts[:] = [0.0, 0.0, 0.0]
                    box.ensure_gpu_voice(starts)
                    assert len(starts) == 3, "at most 3 starts"
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    print("PASS  box supervisor starts the GPU voice only when installed, wanted, and not a worker")


def test_local_voice() -> None:
    asyncio.run(scenario())
    asyncio.run(gate_order())
    box_wiring()


if __name__ == "__main__":
    test_local_voice()
    print("ALL LOCAL VOICE TESTS PASSED")
