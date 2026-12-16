"""Local neural voice next to the model: Kokoro-82M on the same GPU, with word timings for lip-sync.

Why: from a Colab/Kaggle box the free cloud voice (edge-tts) takes 3.5-4.5 s before its first byte
(the box is far from the voice service), which was most of the delay before a companion spoke.
Kokoro synthesises a clause in tens of milliseconds on a T4 and uses well under 1 GB of VRAM, so it
fits beside vLLM.

Run it in a Python that has torch, e.g. the vLLM venv:
    /opt/vllm/bin/pip install "kokoro>=0.9.4" soundfile   (and apt-get install espeak-ng)
    /opt/vllm/bin/python -m sabha.tts_kokoro --port 8802
then start the hub with SABHA_TTS_URL=http://127.0.0.1:8802. The hub keeps edge-tts as the fallback
whenever this server is down or slow, so nothing breaks if it is not running.

API  POST /tts {"text", "voice" (an edge voice id or a kokoro id), "speed"}
  -> {"audio_b64", "mime", "words": [{"t", "d", "text"}] (ms), "ms", "voice"}
     GET /health -> {"ok", "device", "voices"}
This module imports nothing from the hub, so it runs in any venv with aiohttp + kokoro.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import heapq
import io
import itertools
import logging
import re
import threading
import time
import wave

from aiohttp import web

log = logging.getLogger("sabha.tts_kokoro")

# Each companion's edge voice -> the nearest Kokoro voice (accent first, then timbre).
EDGE_TO_KOKORO = {
    "en-US-AvaMultilingualNeural": "af_heart",
    "en-US-EmmaMultilingualNeural": "af_bella",
    "en-IN-NeerjaExpressiveNeural": "af_aoede",  # Kokoro has no Indian-English voice yet
    "en-GB-SoniaNeural": "bf_emma",
    "en-US-AriaNeural": "af_sky",
    "en-US-JennyNeural": "af_sarah",
    "en-GB-LibbyNeural": "bf_isabella",
    "en-US-MichelleNeural": "af_kore",
    "en-AU-NatashaNeural": "bf_alice",
    "en-IE-EmilyNeural": "bf_lily",
}
SR = 24000
WORD = re.compile(r"[A-Za-z0-9₹$€£%]")


def kokoro_voice(voice: str) -> str:
    v = (voice or "").strip()
    if re.fullmatch(r"[abefhijpz][fm]_[a-z]+", v):
        return v
    return EDGE_TO_KOKORO.get(v, "af_heart")


def to_mp3_or_wav(audio) -> tuple[bytes, str]:
    """MP3 keeps the payload ~8x smaller than WAV over a tunnel; WAV when libsndfile lacks MPEG."""
    import numpy as np

    pcm = np.clip(np.asarray(audio, dtype="float32"), -1.0, 1.0)
    try:
        import soundfile as sf

        if "MP3" in sf.available_formats():
            bio = io.BytesIO()
            sf.write(bio, pcm, SR, format="MP3", subtype="MPEG_LAYER_III")
            return bio.getvalue(), "audio/mpeg"
    except Exception as e:  # an old libsndfile, or a missing wheel: fall through to WAV
        log.debug("mp3 encode unavailable: %s", e)
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((pcm * 32767.0).astype("<i2").tobytes())
    return bio.getvalue(), "audio/wav"


class Gate:
    """One synthesis on the GPU at a time, most urgent first (0 = the clause someone is waiting on).

    A caller that gives up while waiting (the page moved on) is skipped, never served late.
    """

    def __init__(self) -> None:
        self.busy = False
        self.waiters: list[tuple[int, int, asyncio.Future]] = []
        self.seq = itertools.count()

    async def acquire(self, priority: int) -> None:
        if not self.busy and not self.waiters:
            self.busy = True
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self.waiters, (priority, next(self.seq), fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()  # granted at the moment we left: pass it on
            raise

    def release(self) -> None:
        while self.waiters:
            _, _, fut = heapq.heappop(self.waiters)
            if not fut.done():
                fut.set_result(None)
                return
        self.busy = False

    @property
    def depth(self) -> int:
        return sum(1 for *_, f in self.waiters if not f.done())


class Engine:
    def __init__(self, device: str | None = None):
        import torch
        from kokoro import KModel, KPipeline

        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        model = KModel().to(self.device).eval()
        # One model, two front ends: American ('a') and British ('b') English.
        self.pipes = {
            "a": KPipeline(lang_code="a", model=model, device=self.device),
            "b": KPipeline(lang_code="b", model=model, device=self.device),
        }
        self.lock = threading.Lock()  # one GPU, one synthesis at a time (each takes ~tens of ms)
        self.warm()

    def warm(self) -> None:
        for vid in sorted(set(EDGE_TO_KOKORO.values())):
            self.synth("Ready.", vid, 1.0)

    def synth(self, text: str, voice: str, speed: float) -> tuple[list, list[dict]]:
        import numpy as np

        vid = kokoro_voice(voice)
        pipe = self.pipes["b" if vid.startswith("b") else "a"]
        parts, words, offset = [], [], 0.0
        with self.lock:
            for r in pipe(text, voice=vid, speed=speed):
                if r.audio is None:
                    continue
                a = r.audio.detach().cpu().numpy() if hasattr(r.audio, "detach") else np.asarray(r.audio)
                for tok in r.tokens or []:
                    st, en = getattr(tok, "start_ts", None), getattr(tok, "end_ts", None)
                    if st is None or en is None or not WORD.search(tok.text or ""):
                        continue
                    words.append({"t": round((offset + st) * 1000), "d": max(40, round((en - st) * 1000)),
                                  "text": tok.text})
                parts.append(a)
                offset += len(a) / SR
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype="float32")
        return audio, words


def make_app(engine: Engine) -> web.Application:
    async def tts(request: web.Request) -> web.Response:
        b = await request.json()
        text = str(b.get("text") or "").strip()[:2000]
        if not text:
            return web.json_response({"error": "nothing to speak"}, status=400)
        try:
            speed = min(1.6, max(0.6, float(b.get("speed") or 1.0)))
        except (TypeError, ValueError):
            speed = 1.0
        t0 = time.perf_counter()
        try:
            prio = max(0, min(3, int(b.get("priority", 1))))
        except (TypeError, ValueError):
            prio = 1
        await gate.acquire(prio)
        try:
            queued_ms = round((time.perf_counter() - t0) * 1000)
            audio, words = await asyncio.to_thread(engine.synth, text, str(b.get("voice") or ""), speed)
        finally:
            gate.release()  # encoding below runs on the CPU while the next clause uses the GPU
        if not len(audio):
            return web.json_response({"error": "empty audio"}, status=502)
        data, mime = await asyncio.to_thread(to_mp3_or_wav, audio)
        ms = round((time.perf_counter() - t0) * 1000)
        return web.json_response({"audio_b64": base64.b64encode(data).decode("ascii"), "mime": mime,
                                  "words": words, "ms": ms, "queued_ms": queued_ms,
                                  "voice": kokoro_voice(str(b.get("voice") or "")),
                                  "duration_ms": round(len(audio) / SR * 1000)})

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "device": engine.device, "queue": gate.depth,
                                  "voices": sorted(set(EDGE_TO_KOKORO.values()))})

    gate = Gate()
    app = web.Application(client_max_size=1 << 20)
    app.router.add_post("/tts", tts)
    app.router.add_get("/health", health)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description="Kokoro voice server for Sabha (GPU next to the model)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8802)
    ap.add_argument("--device", default=None, help="cuda or cpu (default: cuda when available)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    t0 = time.perf_counter()
    engine = Engine(a.device)
    log.info("kokoro ready on %s in %.1fs", engine.device, time.perf_counter() - t0)
    web.run_app(make_app(engine), host=a.host, port=a.port, print=None)


if __name__ == "__main__":
    main()
