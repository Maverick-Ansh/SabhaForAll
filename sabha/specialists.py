"""Specialists: Sabha hires the right model for a task, then comes back to review the work.

The deep model is the orchestrator. It does not do the task itself:

  1 profile    reads the task and turns it into Hugging Face search words, task tags and the kind of model it needs
  2 search     ~50 searches over the Hugging Face API (by words in model ids, by task tag, by downloads / likes /
               trending), then a second round it plans itself after seeing what the first round found
  3 read       the model cards and configs of the 16 best candidates: what each was trained on, its own reported
               scores, its labels, how to call it
  4 choose     ranks three candidates with the evidence for each
  5 brief      writes its successor's brief: the plan, the context, and the exact way to call the chosen model
               (prompt, language codes, label names mapped to the task's labels)
  6 trial      loads the model on the bay GPU (sabha/bay.py), runs it on a few inputs, reads what came out, and
               either keeps the brief, fixes it, or moves to the next candidate
  7 run        the whole task
  8 review     comes back, reads the outputs and writes the report

Everything a job does is in <data>/specialists/<job>/: job.json (state and steps), exchanges.jsonl (every call to
the orchestrator, in and out), candidates.json, cards.json, brief.md, spec.json, outputs.jsonl, report.md.
A specialist that did the work well goes on the roster (<data>/specialists/roster.json), so the next similar task
can hire it again without the search.

The output contract says what the task wants back, so answers can be checked and scored the same way whoever
answers: label (one of labels), entities (spans with one of types), number, code, text.
"""

from __future__ import annotations

import concurrent.futures as cf
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
HF = "https://huggingface.co/"
ENGINE_OF_TAG = {
    "text-classification": ["classify"], "zero-shot-classification": ["zeroshot"], "token-classification": ["tokens"],
    "translation": ["seq2seq"], "summarization": ["seq2seq"], "text2text-generation": ["seq2seq"],
    "text-generation": ["chat"], "automatic-speech-recognition": ["asr"], "image-to-text": ["ocr", "vlm"],
    "image-text-to-text": ["vlm"],
}
ENGINE_NOTES = {
    "classify": "a fine-tuned text classifier (one label per text, fast, exact label set of its own)",
    "zeroshot": "an NLI model that scores any label names you give it (no training on your labels)",
    "tokens": "a token classifier that marks spans in text (named entities and the like)",
    "seq2seq": "an encoder-decoder that rewrites text (translation, summaries)",
    "chat": "a causal language model you prompt (math, code, reasoning, writing); up to ~9B parameters (4-bit above ~4.6B)",
    "asr": "speech to text",
    "ocr": "an image-to-text encoder-decoder that reads text in images (TrOCR style)",
    "vlm": "a small vision-language chat model that reads an image and answers a prompt",
}
OK_LIBS = {"transformers"}
BAD_NAME = re.compile(r"(gguf|awq|gptq|exl2|mlx|onnx|-int[48]|ct2|openvino|bnb-4bit|4bit|8bit|-fp8|nvfp4)", re.I)
MAX_PARAMS = {"chat": 9.5e9, "vlm": 4.8e9}
MAX_PARAMS_OTHER = 3.2e9
OUTPUT_KINDS = ("label", "entities", "number", "code", "text")


def _now() -> float:
    return round(time.time(), 2)


def _hf_token() -> str:
    tok = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or ""
    if tok:
        return tok
    for p in (os.environ.get("SABHA_DATA", ""), "/kaggle/working/sabha_data", "/content/sabha_data"):
        try:
            tok = json.loads(Path(p, "settings.json").read_text("utf-8")).get("hf_token") or ""
        except (OSError, ValueError):
            tok = ""
        if tok:
            return tok
    return ""


# ---------------------------------------------------------------- Hugging Face


class HFHub:
    """The Hugging Face API, with a small cache and a count of calls (the report says how hard it searched)."""

    def __init__(self):
        self.token = _hf_token()
        self.cache: dict[str, object] = {}
        self.calls = 0

    def _open(self, url: str, timeout: float = 25) -> bytes | None:
        hdr = {"User-Agent": "sabha-specialists"}
        if self.token:
            hdr["Authorization"] = "Bearer " + self.token
        for attempt in range(3):
            try:
                self.calls += 1
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404):
                    return None
                if e.code == 429:
                    time.sleep(4 + 4 * attempt)
                    continue
                time.sleep(1 + attempt)
            except Exception:  # noqa: BLE001
                time.sleep(1 + attempt)
        return None

    def json(self, url: str):
        if url in self.cache:
            return self.cache[url]
        raw = self._open(url)
        try:
            val = json.loads(raw) if raw else None
        except ValueError:
            val = None
        self.cache[url] = val
        return val

    def text(self, repo: str, path: str, limit: int = 60000) -> str:
        url = f"{HF}{repo}/raw/main/{path}"
        if url in self.cache:
            return self.cache[url]  # type: ignore[return-value]
        raw = self._open(url)
        val = raw[:limit].decode("utf-8", "replace") if raw else ""
        self.cache[url] = val
        return val

    def search(self, words: str | None, tag: str | None, sort: str = "downloads", limit: int = 40) -> list[dict]:
        q = {"sort": sort, "direction": "-1", "limit": str(limit)}
        if words:
            q["search"] = words
        if tag:
            q["pipeline_tag"] = tag
        url = (HF + "api/models?" + urllib.parse.urlencode(q) + "".join(
            f"&expand[]={x}" for x in ("pipeline_tag", "library_name", "downloads", "likes", "lastModified", "gated", "safetensors", "tags")))
        return [r for r in (self.json(url) or []) if isinstance(r, dict) and r.get("id")]


def _params(r: dict) -> float:
    st = r.get("safetensors") or {}
    if isinstance(st, dict):
        if st.get("total"):
            return float(st["total"])
        if isinstance(st.get("parameters"), dict):
            return float(sum(st["parameters"].values()))
    return 0.0


def _age_days(r: dict) -> float:
    s = str(r.get("lastModified") or "")[:10]
    try:
        t = time.mktime(time.strptime(s, "%Y-%m-%d"))
        return (time.time() - t) / 86400
    except ValueError:
        return 9999


def _fmt_n(x: float) -> str:
    return f"{x / 1e9:.2f}B" if x >= 1e9 else (f"{x / 1e6:.0f}M" if x > 0 else "?")


# ---------------------------------------------------------------- the orchestrator


class Brain:
    """The deep model through its OpenAI-compatible server. Every call is written to exchanges.jsonl."""

    def __init__(self, base_url: str, model: str, log_path: Path | None = None, api_key: str = "sabha"):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model, self.key, self.log_path = model, api_key, log_path
        self.calls, self.seconds, self.tokens = 0, 0.0, 0

    def chat(self, messages: list[dict], max_tokens: int = 1500, temperature: float | None = None, step: str = "") -> str:
        # Qwen's recommended non-thinking sampling (temperature 0.7, top_p 0.8, top_k 20, a presence penalty): near-greedy
        # decoding sent the 4-bit 9B into "X is not the right choice, we need X" loops until max_tokens (seen live).
        # temperature=0.0 asks for plain greedy decoding (the generalist bench answers).
        if temperature is None:
            body = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "temperature": 0.7, "top_p": 0.8,
                    "top_k": 20, "presence_penalty": 1.0, "chat_template_kwargs": {"enable_thinking": False}}
        else:
            body = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature,
                    "chat_template_kwargs": {"enable_thinking": False}}
        t0 = time.time()
        remote = not self.url.startswith(("http://127.0.0.1", "http://localhost"))
        if remote:
            body = {**body, "stream": True, "stream_options": {"include_usage": True}}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        err, text, usage = "", "", {}
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    ctype = r.headers.get("Content-Type", "")
                    if remote and "text/event-stream" in ctype:
                        parts = []
                        for raw in r:
                            line = raw.decode("utf-8", "replace").strip()
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                break
                            try:
                                ev = json.loads(payload)
                            except ValueError:
                                continue
                            if ev.get("usage"):
                                usage = ev["usage"]
                            for ch in ev.get("choices") or []:
                                parts.append((ch.get("delta") or {}).get("content") or "")
                        text = "".join(parts).strip()
                    else:
                        data = json.loads(r.read())
                        text = (data["choices"][0]["message"].get("content") or "").strip()
                        usage = data.get("usage") or {}
                err = ""
                break
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}"
                time.sleep(3 + 5 * attempt)
        text = cut_loop(re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip())
        dt = time.time() - t0
        self.calls += 1
        self.seconds += dt
        self.tokens += int(usage.get("total_tokens") or 0)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": _now(), "step": step, "seconds": round(dt, 2), "messages": messages, "answer": text,
                                    "usage": usage, "error": err}, ensure_ascii=False) + "\n")
        if err and not text:
            raise RuntimeError(f"the orchestrator did not answer: {err}")
        return text

    def json(self, system: str, user: str, max_tokens: int = 1500, step: str = "") -> dict:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        text = self.chat(msgs, max_tokens, step=step)
        val = parse_json(text)
        if isinstance(val, dict):
            return val
        # a fresh try (the broken answer is not fed back: a loop in it pulls the retry into the same loop), kept short
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": user + "\n\nReply with the JSON object only: no prose, no code fence, every text "
                                                   "field one or two short sentences."}]
        text2 = self.chat(msgs, max_tokens, step=step + ":retry")
        val = parse_json(text2)
        if isinstance(val, dict):
            return val
        val = salvage_json(text2) or salvage_json(text)  # the fields that came through whole
        if val:
            return val
        raise RuntimeError(f"the orchestrator's {step} answer was not JSON: {text[:300]}")


def cut_loop(text: str, unit: int = 30, times: int = 4) -> str:
    """Cut an answer where it starts repeating itself: a 30-character piece seen 4 times means the model is looping."""
    if len(text) < unit * times * 2:
        return text
    for i in range(0, len(text) - unit, 10):
        piece = text[i:i + unit]
        if text.count(piece) >= times:
            j = text.find(piece, text.find(piece, text.find(piece) + 1) + 1)  # keep up to the third copy
            return text[:j].rstrip() + " [looped; cut]"
    return text


def salvage_json(text: str) -> dict:
    """From a broken or cut-off JSON answer, the "key": "string" and "key": [strings] pairs that came through whole."""
    out: dict = {}
    for k, v in re.findall(r'"(\w+)"\s*:\s*"((?:[^"\\]|\\.)*)"', text or ""):
        out.setdefault(k, v.replace('\\"', '"'))
    for k, v in re.findall(r'"(\w+)"\s*:\s*\[([^\]]*)\]', text or ""):
        items = re.findall(r'"((?:[^"\\]|\\.)*)"', v)
        if items:
            out.setdefault(k, items)
    return out


def parse_json(text: str):
    """The first JSON object in a model's answer, tolerating code fences, prose around it and trailing commas."""
    if not text:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M)
    start = s.find("{")
    while start >= 0:
        depth, instr, esc = 0, False, False
        for i in range(start, len(s)):
            c = s[i]
            if instr:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    instr = False
                continue
            if c == '"':
                instr = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    chunk = s[start:i + 1]
                    for cand in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):
                        try:
                            return json.loads(cand)
                        except ValueError:
                            pass
                    break
        start = s.find("{", start + 1)
    return None


# ---------------------------------------------------------------- output contract: model answers -> task answers


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


def to_label(raw, labels: list[str], label_map: dict) -> str | None:
    text = raw.get("label") if isinstance(raw, dict) else raw
    if text is None:
        return None
    text = str(text)
    lm = {_norm(k): v for k, v in (label_map or {}).items()}
    if _norm(text) in lm and lm[_norm(text)] in labels:
        return lm[_norm(text)]
    for lab in labels:
        if _norm(text) == _norm(lab):
            return lab
    # a sentence: the label it names (the last one named wins over earlier mentions: "not X, it is Y")
    low, best, pos = " " + _norm(text) + " ", None, -1
    for lab in sorted(labels, key=len, reverse=True):
        i = low.rfind(" " + _norm(lab) + " ")
        if i > pos:
            best, pos = lab, i
    if best is None:
        for k, v in lm.items():
            if k and (" " + k + " ") in low and v in labels:
                return v
    return best


def to_entities(raw, types: list[str], type_map: dict) -> list[dict]:
    if isinstance(raw, str):
        val = parse_json("{\"e\": " + raw[raw.find("["):raw.rfind("]") + 1] + "}") if "[" in raw else None
        raw = (val or {}).get("e") or []
    tm = {_norm(k): v for k, v in (type_map or {}).items()}
    out = []
    for e in raw or []:
        if not isinstance(e, dict):
            continue
        txt = " ".join(str(e.get("text") or "").replace(" ##", "").split())
        if txt.startswith("##") and out:  # a word piece the tagger split off: it belongs to the entity before it
            out[-1]["text"] += txt[2:]
            continue
        t = re.sub(r"^[BIES]-", "", str(e.get("type") or ""))
        t = tm.get(_norm(t), t)
        t = next((x for x in types if _norm(x) == _norm(t)), None)
        if t and txt:
            out.append({"text": txt, "type": t})
    return out


NUM = r"-?\d[\d,]*(?:\.\d+)?"


def to_number(raw) -> str | None:
    s = str(raw or "")
    for pat in (r"####\s*\$?(" + NUM + ")", r"\\boxed\{\s*\$?(" + NUM + r")\s*\}", r"[Aa]nswer\s*[:is]*\s*\$?(" + NUM + ")"):
        m = re.findall(pat, s)
        if m:
            return m[-1].replace(",", "")
    m = re.findall(NUM, s)
    return m[-1].replace(",", "").rstrip(".") if m else None


def to_code(raw) -> str:
    s = str(raw or "")
    blocks = re.findall(r"```(?:python|py)?\s*\n(.*?)```", s, re.S)
    if blocks:
        withdef = [b for b in blocks if "def " in b]
        return (withdef or blocks)[0]
    m = re.search(r"```(?:python|py)?\s*\n(.*)$", s, re.S)  # an unclosed fence (ran out of tokens)
    return m.group(1) if m else s


def to_text(raw) -> str:
    s = str(raw or "").strip()
    s = re.sub(r"^(here is|here's)[^:\n]{0,60}:\s*", "", s, flags=re.I)
    return s.strip().strip('"').strip()


def _grams(s: str, n: int = 3) -> dict:
    # case and punctuation are style, not content: LibriSpeech answers are ALL CAPS, Whisper writes "In fact, he is",
    # and a case-sensitive match scored Whisper 0% so the bake-off hired a far worse model
    s = " ".join(re.sub(r"[^\w\s]", " ", str(s or "").lower()).split())
    out: dict = {}
    for i in range(max(0, len(s) - n + 1)):
        out[s[i:i + n]] = out.get(s[i:i + n], 0) + 1
    return out


def agreement(output: dict, got, truth) -> float | None:
    """0..1: how close an answer is to the known one (label/number exact, entities F1, text character 3-gram F1)."""
    k = output.get("kind")
    if k == "code" or truth in (None, ""):
        return None
    if k == "label":
        return 1.0 if got is not None and _norm(got) == _norm(truth) else 0.0
    if k == "number":
        try:
            return 1.0 if abs(float(got) - float(truth)) < 1e-6 else 0.0
        except (TypeError, ValueError):
            return 0.0
    if k == "entities":
        gold = [(_norm(e.get("text")), e.get("type")) for e in truth or [] if isinstance(e, dict)]
        pred = [(_norm(e.get("text")), e.get("type")) for e in got or [] if isinstance(e, dict)]
        g, tp = list(gold), 0
        for e in pred:
            if e in g:
                tp += 1
                g.remove(e)
        if not gold and not pred:
            return 1.0
        return 2 * tp / max(1, len(gold) + len(pred))
    a, b = _grams(got), _grams(truth)
    if not a or not b:
        return 0.0
    m = sum(min(v, b.get(key, 0)) for key, v in a.items())
    pr, rc = m / sum(a.values()), m / sum(b.values())
    return 2 * pr * rc / max(1e-9, pr + rc)


def finalize(raw, output: dict, maps: dict):
    k = output.get("kind")
    if raw is None:
        return None
    if k == "label":
        return to_label(raw, output.get("labels") or [], maps.get("label_map") or {})
    if k == "entities":
        return to_entities(raw, output.get("types") or [], maps.get("type_map") or {})
    if k == "number":
        return to_number(raw)
    if k == "code":
        return to_code(raw)
    return to_text(raw)


def contract_text(output: dict) -> str:
    k = output.get("kind")
    if k == "label":
        return f"one label per input, exactly one of: {', '.join(output.get('labels') or [])}"
    if k == "entities":
        return f"the entity spans in each input, each typed as one of: {', '.join(output.get('types') or [])}"
    if k == "number":
        return "one number per input (the final answer)"
    if k == "code":
        return "working Python code per input"
    return "text per input" + (f" ({output['note']})" if output.get("note") else "")


# ---------------------------------------------------------------- the job


SYSTEM = ("You are the orchestrator of Sabha. You never do the task yourself. You find the best specialist model on "
          "Hugging Face for it, write that specialist's brief, try it, fix it, and review its work. Smaller models "
          "trained for exactly this task usually beat big general ones; prefer evidence (the card's own scores on a "
          "matching benchmark, what it was fine-tuned on, downloads from real users) over names. The model runs on one "
          "NVIDIA T4 (15 GB, fp16, no bf16) with the code Hugging Face Transformers ships. Answer with one JSON object.")


def hf_cache_dir() -> Path:
    """Where transformers keeps downloads (HF_HUB_CACHE, else HF_HOME/hub, else ~/.cache/huggingface/hub)."""
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"])
    return Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface") / "hub"


def disk_free(path: Path) -> float:
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except (OSError, AttributeError):
        import shutil
        return shutil.disk_usage(path).free


TIGHT_DISK = float(os.environ.get("SABHA_BAY_TIGHT_GB", "40")) * 1e9  # under this much free, the bay evicts after each trial


def evict(repo: str) -> float:
    """Delete one model's download from the cache; returns the bytes freed (the roster re-downloads it when hired again)."""
    import shutil
    d = hf_cache_dir() / ("models--" + repo.replace("/", "--"))
    if not d.exists():
        return 0.0
    # snapshot files are links into the weights: models--x/blobs (older hubs) or one shared hub/blobs store
    # (huggingface_hub 1.x). Deleting only the folder leaves the shared weights behind (13 GB seen).
    files = set()
    for f in d.rglob("*"):
        try:
            if f.is_symlink() and f.resolve().is_file():
                files.add(f.resolve())
            elif f.is_file():
                files.add(f)
        except OSError:
            pass
    size = 0.0
    for f in files:
        try:
            size += f.stat().st_size
            f.unlink()
        except OSError:
            pass
    shutil.rmtree(d, ignore_errors=True)
    return size


def _pick_bay_gpu() -> str:
    """Pick the GPU with the most free VRAM (instead of blindly hardcoding GPU 1, which may host vLLM reader)."""
    env_gpu = os.environ.get("SABHA_BAY_GPU")
    if env_gpu is not None and env_gpu != "":
        return env_gpu
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        best = None
        for ln in out.splitlines():
            parts = [x.strip() for x in ln.split(",")]
            if len(parts) >= 2 and parts[0].isdigit():
                idx, free_mb = parts[0], float(parts[1])
                if best is None or free_mb > best[0]:
                    best = (free_mb, idx)
        if best is not None:
            return best[1]
    except Exception:  # noqa: BLE001
        pass
    return "1"


class Job:
    def __init__(self, task: dict, home: Path, brain_url: str, brain_model: str = "deep", bay_gpu: str | None = None,
                 on_step=None, max_candidates: int = 3, trial_n: int = 3, run_timeout_s: int = 3600, brain_key: str = "sabha"):
        self.task = task
        self.id = task.get("id") or ("sp_" + time.strftime("%m%d_%H%M%S"))
        self.dir = Path(home) / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.brain = Brain(brain_url, brain_model, self.dir / "exchanges.jsonl", api_key=brain_key or "sabha")
        self.hf = HFHub()
        self.bay_gpu = bay_gpu if bay_gpu is not None else _pick_bay_gpu()
        self.on_step = on_step
        self.max_candidates, self.trial_n, self.run_timeout_s = max_candidates, trial_n, run_timeout_s
        self.tried: list[dict] = []  # candidates turned down after they ran (the bake-off picks among them)
        self.disk_room = disk_free(hf_cache_dir()) - 3e9  # leave 3 GB for everything else
        self.ex_by_hf: dict[str, dict] = {}  # each candidate's last check on the examples with known answers
        self.state = {"id": self.id, "title": task.get("title") or task.get("brief", "")[:60], "brief": task.get("brief", ""),
                      "status": "starting", "steps": [], "created": _now(), "timing": {}, "attempts": []}
        self._t: dict[str, float] = {}
        self.items = list(task.get("items") or [])
        # a few inputs with their correct answers, as the owner would show a new hire: every trial is scored on them
        self.examples = [x for x in (task.get("examples") or []) if isinstance(x, dict) and x.get("truth") not in (None, "")][:8]
        with open(self.dir / "inputs.jsonl", "w", encoding="utf-8") as f:
            for x in self.items:
                f.write(json.dumps({k: v for k, v in x.items() if k != "truth"}, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------ bookkeeping

    def step(self, text: str, status: str | None = None, **data) -> None:
        if status:
            self.state["status"] = status
        self.state["steps"].append({"t": _now(), "text": text, **({"data": data} if data else {})})
        self.save()
        if self.on_step:
            try:
                self.on_step(self, text, data)
            except Exception:  # noqa: BLE001
                pass

    def save(self) -> None:
        from .util import atomic_write_json
        self.state["updated"] = _now()
        self.state["orchestrator"] = {"calls": self.brain.calls, "seconds": round(self.brain.seconds, 1), "tokens": self.brain.tokens}
        self.state["hf_calls"] = self.hf.calls
        atomic_write_json(self.dir / "job.json", self.state, indent=1, default=str)

    def _w(self, name: str, obj) -> None:
        (self.dir / name).write_text(obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1, default=str), "utf-8")

    def tick(self, name: str) -> None:
        self._t[name] = time.time()

    def tock(self, name: str) -> None:  # adds up: a step that runs twice (two trials) counts both
        t = self.state["timing"]
        t[name] = round(t.get(name, 0) + time.time() - self._t.get(name, time.time()), 1)

    def _samples(self, n: int = 2) -> str:
        out = []
        for x in self.items[:n]:
            if x.get("text") is not None:
                out.append("TEXT: " + str(x["text"])[:500])
            elif x.get("audio"):
                out.append(f"AUDIO FILE: {Path(x['audio']).name}")
            elif x.get("image"):
                out.append(f"IMAGE FILE: {Path(x['image']).name}")
        return "\n".join(f"  {i + 1}. {s}" for i, s in enumerate(out)) or "  (none)"

    def _examples_text(self, n: int = 5, cut: int = 400) -> str:
        if not self.examples:
            return ""
        rows = [f"  INPUT: {self._show(x)[:cut]}\n  CORRECT ANSWER: {json.dumps(x['truth'], ensure_ascii=False)[:cut]}" for x in self.examples[:n]]
        return "EXAMPLES WITH THE CORRECT ANSWERS (from the owner):\n" + "\n".join(rows) + "\n"

    def example_check(self, ex_rows: list[dict], maps: dict) -> dict | None:
        """How the specialist did on the examples with known answers (its answers next to the correct ones)."""
        if not self.examples or not ex_rows:
            return None
        out, byid = self.task["output"], {"ex:" + str(x["id"]): x for x in self.examples}
        scores, lines = [], []
        for r in ex_rows:
            x = byid.get(str(r["id"]))
            if not x:
                continue
            got = finalize(r.get("raw"), out, maps)
            sc = agreement(out, got, x.get("truth"))
            if sc is not None:
                scores.append(sc)
            lines.append(f"INPUT: {self._show(x)[:300]}\n  CORRECT: {json.dumps(x.get('truth'), ensure_ascii=False)[:260]}\n"
                         f"  MODEL: {json.dumps(got, ensure_ascii=False)[:260]}" + (f"  (agreement {sc:.2f})" if sc is not None else ""))
        mean = sum(scores) / len(scores) if scores else None
        return {"n": len(lines), "score": round(mean, 3) if mean is not None else None,
                "score_text": f"{mean:.0%} agreement" if mean is not None else "not scored (read them)", "detail": "\n".join(lines[:6])}

    # ------------------------------------------------------------ 1 profile

    def profile(self) -> dict:
        self.tick("profile")
        out = self.task.get("output") or {}
        tags = ", ".join(sorted(ENGINE_OF_TAG))
        engines = "\n".join(f"  {k}: {v}" for k, v in ENGINE_NOTES.items())
        user = f"""TASK (from the owner): {self.task.get('brief')}
INPUTS: {len(self.items)} {self.task.get('modality', 'text')} inputs. The first ones:
{self._samples()}
WHAT MUST COME BACK: {contract_text(out) if out else 'decide it'}
{self._examples_text(2, 300)}
Kinds of specialist the box can run (engine: what it is):
{engines}
Hugging Face task tags: {tags}

How Hugging Face search works: the search words match text INSIDE MODEL IDS (owner/name), not descriptions. So
search with short id fragments people put in model names: a task word ("ner", "sentiment", "summarization",
"whisper", "ocr"), a domain ("finance", "medical", "legal"), a dataset or benchmark name the model might be tuned
on, a language code ("hi", "en-hi"), a known family ("bert", "roberta", "deberta", "t5", "bart", "qwen", "coder",
"math"). One or two words each, hyphenated forms too.

Reply with JSON:
{{"understanding": "one sentence: what the task really is",
  "modality": "text|audio|image",
  "output_kind": "label|entities|number|code|text",
  "engines": ["the engines that could do it, best first"],
  "hf_tags": ["the 1 to 3 task tags to search under, best first"],
  "queries": ["10 to 14 search phrases as described"],
  "good_looks_like": "what would make one candidate clearly better than another"}}"""
        p = self.brain.json(SYSTEM, user, 900, step="profile")
        p["engines"] = [e for e in p.get("engines") or [] if e in ENGINE_NOTES] or ["chat"]
        p["hf_tags"] = [t for t in p.get("hf_tags") or [] if t in ENGINE_OF_TAG][:3] or \
            [t for t, es in ENGINE_OF_TAG.items() if p["engines"][0] in es][:1]
        p["queries"] = [" ".join(str(q).split())[:40] for q in p.get("queries") or [] if str(q).strip()][:14]
        if not out:
            k = p.get("output_kind") if p.get("output_kind") in OUTPUT_KINDS else "text"
            self.task["output"] = {"kind": k}
        self.state["profile"] = p
        self._w("profile.json", p)
        self.tock("profile")
        self.step(f"understood: {p.get('understanding', '')[:200]} | engines {p['engines']} | tags {p['hf_tags']} | "
                  f"{len(p['queries'])} search phrases", "searching")
        return p

    # ------------------------------------------------------------ 2 search

    def _engine_for(self, r: dict, engines: list[str]) -> str | None:
        for e in ENGINE_OF_TAG.get(r.get("pipeline_tag") or "", []):
            if e in engines:
                return e
        return None

    def _keep(self, r: dict, engines: list[str]) -> tuple[bool, str]:
        eng = self._engine_for(r, engines)
        if not eng:
            return False, f"task tag {r.get('pipeline_tag')} does not fit"
        lib = r.get("library_name") or ("transformers" if "transformers" in (r.get("tags") or []) else "")
        if lib not in OK_LIBS:
            return False, f"library {lib or 'unknown'}"
        if r.get("gated"):
            return False, "gated"
        tags = set(r.get("tags") or [])
        if "custom_code" in tags:
            return False, "needs its own code"
        if BAD_NAME.search(r["id"].split("/")[-1]) and eng not in ("classify", "tokens"):
            return False, "a quantized or converted copy"
        n = _params(r)
        cap = MAX_PARAMS.get(eng, MAX_PARAMS_OTHER)
        if n and n > cap:
            return False, f"{_fmt_n(n)} parameters is more than a T4 holds for this kind ({_fmt_n(cap)})"
        if n and n * 2 > self.disk_room:  # the download is about 2 bytes per parameter (fp16/bf16 weights)
            return False, f"its download (about {n * 2 / 1e9:.0f} GB) does not fit the {self.disk_room / 1e9:.0f} GB of free disk"
        return True, eng

    def _merge(self, pool: dict, res: list[dict], how: str) -> int:
        new = 0
        for r in res:
            cur = pool.get(r["id"])
            if cur is None:
                pool[r["id"]] = cur = dict(r, hits=0, via=[])
                new += 1
            cur["hits"] += 1
            if len(cur["via"]) < 6:
                cur["via"].append(how)
        return new

    def _run_searches(self, jobs: list[tuple], pool: dict) -> int:
        new = 0
        with cf.ThreadPoolExecutor(8) as ex:
            futs = {ex.submit(self.hf.search, w, t, s, lim): (w, t, s) for (w, t, s, lim) in jobs}
            for fu in cf.as_completed(futs):
                w, t, s = futs[fu]
                try:
                    new += self._merge(pool, fu.result(), f"{w or '*'}|{t or 'any'}|{s}")
                except Exception:  # noqa: BLE001
                    pass
        return new

    def _prior(self, r: dict, tags: list[str]) -> float:
        dl, likes, age = float(r.get("downloads") or 0), float(r.get("likes") or 0), _age_days(r)
        s = math.log10(dl + 1) + 0.6 * math.log10(likes + 1) + 0.35 * min(int(r.get("hits") or 0), 6)
        s += 0.5 if age < 365 else (0.25 if age < 730 else 0)
        s += 0.8 if tags and r.get("pipeline_tag") == tags[0] else 0.3
        s -= 0.3 if not _params(r) else 0
        return round(s, 3)

    def search(self, p: dict) -> list[dict]:
        self.tick("search")
        pool: dict[str, dict] = {}
        tags, qs = p["hf_tags"], p["queries"]
        jobs = [(q, None, "downloads", 40) for q in qs] + [(q, t, "downloads", 40) for q in qs for t in tags[:2]]
        jobs += [(None, t, s, 60) for t in tags for s in ("downloads", "likes", "trendingScore")]
        n1 = len(jobs)
        self._run_searches(jobs, pool)
        kept = self._rank(pool, p)
        self.step(f"round 1: {n1} searches, {len(pool)} models seen, {len(kept)} fit the box and the task")
        # round 2: the orchestrator looks at what came back and searches for what is missing
        top = "\n".join(f"  {r['id']}  [{r.get('pipeline_tag')}, {int(r.get('downloads') or 0):,} downloads, {_fmt_n(_params(r))}]"
                        for r in kept[:30])
        user = f"""TASK: {self.task.get('brief')}
The first search round found these candidates (best first by downloads, likes, recency and how many searches hit them):
{top or '  (nothing usable)'}

Look for what is missing: models fine-tuned on exactly this domain, data or language, newer versions of a family
that appears above, the benchmark or dataset names such models carry in their ids. Remember: search words match
words inside model ids. Reply with JSON: {{"queries": ["4 to 8 NEW search phrases"], "why": "one sentence"}}"""
        try:
            r2 = self.brain.json(SYSTEM, user, 400, step="search2")
        except RuntimeError:
            r2 = {}
        q2 = [" ".join(str(q).split())[:40] for q in r2.get("queries") or [] if str(q).strip() and str(q) not in qs][:8]
        jobs2 = [(q, None, "downloads", 40) for q in q2] + [(q, tags[0], "downloads", 40) for q in q2 if tags]
        new = self._run_searches(jobs2, pool) if jobs2 else 0
        kept = self._rank(pool, p)
        self.state["search"] = {"queries": qs, "queries_round2": q2, "round2_why": r2.get("why", ""), "searches": n1 + len(jobs2),
                                "models_seen": len(pool), "models_fit": len(kept)}
        self._w("candidates.json", [{k: r.get(k) for k in ("id", "pipeline_tag", "library_name", "downloads", "likes", "lastModified",
                                                             "hits", "via", "prior", "engine")} | {"params": _params(r)} for r in kept[:80]])
        self.tock("search")
        self.step(f"round 2 ({r2.get('why', '')[:120]}): {len(jobs2)} more searches with {q2}, {new} new models; "
                  f"{len(pool)} seen in all, {len(kept)} fit", "reading")
        return kept

    def _rank(self, pool: dict, p: dict) -> list[dict]:
        kept = []
        for r in pool.values():
            ok, eng = self._keep(r, p["engines"])
            if ok:
                r["engine"], r["prior"] = eng, self._prior(r, p["hf_tags"])
                kept.append(r)
        kept.sort(key=lambda r: -r["prior"])
        return kept

    # ------------------------------------------------------------ 3 read

    def card(self, r: dict) -> dict:
        rid = r["id"]
        readme = self.hf.text(rid, "README.md")
        cfg = parse_json(self.hf.text(rid, "config.json", 200000) or "") or {}
        front, body = "", readme
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n", readme, re.S)
        if m:
            front, body = m.group(1), readme[m.end():]
        meta = {}
        for key in ("language", "datasets", "base_model", "license", "metrics"):
            mm = re.search(rf"^{key}:\s*(.*?)(?=^\w[\w-]*:|\Z)", front, re.S | re.M)
            if mm:
                meta[key] = " ".join(x.strip(" -'\"") for x in mm.group(1).split("\n") if x.strip())[:200]
        results, last = [], ""
        for ln in front.splitlines():  # model-index: name/type then value
            a = re.match(r"\s*-?\s*(name|type):\s*(.+)", ln)
            v = re.match(r"\s*-?\s*value:\s*(.+)", ln)
            if a:
                last = a.group(2).strip().strip("'\"")[:60]
            elif v and last:
                results.append(f"{last}: {v.group(1).strip()[:20]}")
        text = re.sub(r"<[^>]+>|!\[[^\]]*\]\([^)]*\)|\[!\[.*?\)\]\(.*?\)", " ", body)
        code = re.findall(r"```(?:python|py)\s*\n(.*?)```", text, re.S)
        prose = re.sub(r"```.*?```", " ", text, flags=re.S)
        lines = [ln.strip() for ln in prose.splitlines() if ln.strip()]
        scores = [ln[:170] for ln in lines if re.search(r"\d", ln) and re.search(
            r"accura|f1|wer|cer|bleu|chrf|rouge|pass@|exact|precision|recall|score|gsm|humaneval|mmlu|eval", ln, re.I)][:8]
        desc = " ".join(ln for ln in lines if not ln.startswith("|") and len(ln) > 30)[:900]
        id2 = cfg.get("id2label") or {}
        if r.get("engine") == "ocr" and cfg.get("model_type") not in (None, "vision-encoder-decoder"):
            r["engine"] = "vlm"  # tagged image-to-text, but a vision-language chat model, not an encoder-decoder
        info = {"hf": rid, "engine": r.get("engine"), "tag": r.get("pipeline_tag"), "downloads": r.get("downloads"), "likes": r.get("likes"),
                "updated": str(r.get("lastModified") or "")[:10], "params": _fmt_n(_params(r)), "model_type": cfg.get("model_type"),
                "arch": (cfg.get("architectures") or [None])[0], "custom_code": bool(cfg.get("auto_map")),
                "labels": [str(v) for v in id2.values()][:40] if 0 < len(id2) <= 40 else (f"{len(id2)} labels" if id2 else None),
                "meta": meta, "card_results": results[:10], "card_score_lines": scores, "about": desc,
                "usage": (code[0][:600] if code else ""), "card_chars": len(readme)}
        if r.get("engine") == "chat":
            tc = self.hf.text(rid, "tokenizer_config.json", 400000)
            info["chat_template"] = ("chat_template" in tc) or bool(self.hf.text(rid, "chat_template.jinja", 2000))
        return info

    def read(self, kept: list[dict], n: int = 16) -> list[dict]:
        self.tick("read")
        with cf.ThreadPoolExecutor(8) as ex:
            cards = list(ex.map(self.card, kept[:n]))
        cards = [c for c in cards if not c["custom_code"]]
        self.state["cards_brief"] = [{"hf": c["hf"], "tag": c["tag"], "engine": c["engine"]} for c in cards]
        self._w("cards.json", cards)
        self.tock("read")
        self.step(f"read {len(cards)} model cards and configs", "choosing")
        return cards

    # ------------------------------------------------------------ 4 choose

    def choose(self, cards: list[dict]) -> list[dict]:
        self.tick("choose")
        out = self.task["output"]
        def short(c):
            bits = [f"### {c['hf']}  ({c['engine']}, {c['tag']}, {c['params']} params, {int(c['downloads'] or 0):,} downloads, "
                    f"{c['likes']} likes, updated {c['updated']})"]
            if c.get("meta"):
                bits.append("meta: " + "; ".join(f"{k}={v}" for k, v in c["meta"].items()))
            if c.get("labels"):
                bits.append(f"its labels: {c['labels']}")
            if c.get("card_results"):
                bits.append("card results: " + "; ".join(c["card_results"]))
            if c.get("card_score_lines"):
                bits.append("score lines: " + " / ".join(c["card_score_lines"][:4]))
            if c.get("about"):
                bits.append("about: " + c["about"][:420])
            if c["engine"] == "chat":
                bits.append(f"chat template: {'yes' if c.get('chat_template') else 'NO'}")
            return "\n".join(bits)
        roster = self.roster_hint()
        user = f"""TASK: {self.task.get('brief')}
MUST COME BACK: {contract_text(out)}
INPUTS ({len(self.items)}), first ones:
{self._samples()}
What good looks like: {self.state.get('profile', {}).get('good_looks_like', '')}
{self._examples_text(3, 250)}{roster}
CANDIDATES (from {self.state.get('search', {}).get('models_seen', '?')} models seen; these fit the T4 and the task):

{chr(10).join(short(c) for c in cards)}

Rank the best 3 to hire, best first. Weigh: trained or fine-tuned on this exact kind of input and output; the card's
own scores on a matching benchmark; label set that matches what must come back (or can be mapped onto it);
real-world use (downloads); size (smaller is faster when quality is equal). A chat model needs a chat template.
Reply with JSON:
{{"ranking": [{{"hf": "owner/name", "why": "two sentences", "evidence": "the facts from its card that convinced you",
              "risk": "what could go wrong"}}],
  "passed_over": [{{"hf": "owner/name", "why": "one line"}}]}}"""
        res = self.brain.json(SYSTEM, user, 1400, step="choose")
        byid = {c["hf"]: c for c in cards}
        rank = []
        for x in res.get("ranking") or []:
            hf = str(x.get("hf") or "").strip()
            if hf in byid and hf not in [y["hf"] for y in rank]:
                rank.append({**x, "hf": hf, "engine": byid[hf]["engine"]})
        for c in cards:  # the orchestrator named fewer than needed: the best by prior fill in
            if len(rank) >= self.max_candidates:
                break
            if c["hf"] not in [y["hf"] for y in rank]:
                rank.append({"hf": c["hf"], "engine": c["engine"], "why": "next best by downloads, likes and search hits",
                             "evidence": "", "risk": "", "filler": True})
        self.state["shortlist"] = rank[:self.max_candidates]
        self.state["passed_over"] = res.get("passed_over") or []
        self.tock("choose")
        self.step("shortlist: " + " > ".join(x["hf"] for x in rank[:self.max_candidates]), "briefing")
        return rank[:self.max_candidates]

    # ------------------------------------------------------------ 5 brief (the successor)

    SPEC_HELP = {
        "classify": '{"max_length": 512}',
        "zeroshot": '{"labels": ["label names phrased so an NLI model understands them"], "hypothesis_template": "This text is {}."}',
        "tokens": '{"aggregation": "first"}',
        "seq2seq": '{"prefix": "a task prefix if the card uses one (T5: \\"summarize: \\"), else empty", "src_lang": "the tokenizer\'s source language code if it is multilingual (e.g. NLLB eng_Latn), else empty", "tgt_lang": "the target language code if multilingual, else empty", "max_new_tokens": 256, "gen": {"num_beams": 4}}',
        "chat": '{"system": "the system prompt", "template": "the user message, with {input} where the input goes", "max_new_tokens": 512}',
        "asr": '{"call_kwargs": {"language": "en"}}',
        "ocr": '{"max_new_tokens": 64}',
        "vlm": '{"template": "the prompt that goes with each image", "max_new_tokens": 128}',
    }

    def brief(self, cand: dict, card: dict) -> dict:
        self.tick("brief:" + cand["hf"])
        out, eng = self.task["output"], cand["engine"]
        maps_help = ""
        if out.get("kind") == "label":
            maps_help = ('"label_map": {"each label the model can give": "the task label it means"}  (the task labels: '
                         + ", ".join(out.get("labels") or []) + ")")
        elif out.get("kind") == "entities":
            maps_help = ('"type_map": {"each entity type the model gives (without B-/I-)": "the task type it means"}  (the task types: '
                         + ", ".join(out.get("types") or []) + ")")
        facts = {k: card.get(k) for k in ("hf", "engine", "tag", "params", "model_type", "arch", "labels", "meta", "card_results", "usage", "chat_template")}
        user = f"""You hired {cand['hf']} for this task. Write its brief: the plan, the context, and the exact way to call it.
TASK: {self.task.get('brief')}
MUST COME BACK: {contract_text(out)}
INPUTS ({len(self.items)}), first ones:
{self._samples()}
{self._examples_text(5, 500)}WHY YOU HIRED IT: {cand.get('why', '')}
FACTS FROM ITS CARD AND CONFIG: {json.dumps(facts, ensure_ascii=False)[:2500]}

The box runs it as engine "{eng}" ({ENGINE_NOTES[eng]}). The spec fields for this engine: {self.SPEC_HELP[eng]}
After the model answers, the box pulls out the {out.get('kind')} automatically{' (a number: the last number, or after ####)' if out.get('kind') == 'number' else ''}{' (code: the first ```python block)' if out.get('kind') == 'code' else ''}.
For math, code or anything that needs reasoning, let a chat specialist work step by step and end with its answer: the
box pulls the answer out, so never ask for the bare answer alone. Label maps must cover every label the model can give.
Reply with JSON:
{{"plan": "3 to 6 short steps the specialist follows, and why this setup",
  "context": "what the specialist must know about the inputs and the goal",
  "spec": {self.SPEC_HELP[eng]}{(','+chr(10)+'  '+maps_help) if maps_help else ''},
  "success": "how you will judge its answers when you review them"}}"""
        b = self.brain.json(SYSTEM, user, 1400, step="brief")
        spec = {k: v for k, v in (b.get("spec") or {}).items() if v not in ("", None)}
        spec.update(model=cand["hf"], engine=eng)
        if eng == "zeroshot" and not spec.get("labels"):
            spec["labels"] = out.get("labels") or []
        n = next((c for c in [card]), {}).get("params", "?")
        try:
            spec["params"] = float(str(n).rstrip("BM")) * (1e9 if str(n).endswith("B") else 1e6)
        except ValueError:
            pass
        maps = {"label_map": b.get("label_map") or {}, "type_map": b.get("type_map") or {}}
        self.tock("brief:" + cand["hf"])
        return {"plan": b.get("plan", ""), "context": b.get("context", ""), "success": b.get("success", ""), "spec": spec, "maps": maps}

    def write_brief(self, cand: dict, br: dict, note: str = "") -> None:
        def as_text(x):
            return "\n".join(f"- {y}" for y in x) if isinstance(x, list) else str(x)
        md = [f"# Brief for {cand['hf']}", "", f"**Task:** {self.task.get('brief')}", "",
              f"**What must come back:** {contract_text(self.task['output'])}", "",
              f"**Why this model:** {cand.get('why', '')}", "", f"**Evidence:** {cand.get('evidence', '')}", "",
              f"**Risk:** {cand.get('risk', '')}", "", "## Plan", "", as_text(br.get("plan")), "", "## Context", "", as_text(br.get("context")), "",
              "## How it is called", "", "```json", json.dumps(br["spec"], ensure_ascii=False, indent=1), "```", ""]
        if any(br["maps"].values()):
            md += ["## Its answers mapped to the task's", "", "```json", json.dumps(br["maps"], ensure_ascii=False, indent=1), "```", ""]
        md += ["## Success looks like", "", as_text(br.get("success")), ""]
        if note:
            md += ["## Changes after the trial", "", note, ""]
        self._w("brief.md", "\n".join(md))
        self._w("spec.json", {"spec": br["spec"], "maps": br["maps"]})

    # ------------------------------------------------------------ 6 bay runs

    def bay(self, spec: dict, items: list[dict], tag: str) -> tuple[dict, list[dict]]:
        sp, ip, op = self.dir / f"spec.{tag}.json", self.dir / f"in.{tag}.jsonl", self.dir / f"out.{tag}.jsonl"
        sp.write_text(json.dumps(spec, ensure_ascii=False), "utf-8")
        with open(ip, "w", encoding="utf-8") as f:
            for x in items:
                f.write(json.dumps({k: v for k, v in x.items() if k != "truth"}, ensure_ascii=False) + "\n")
        env = {**os.environ, "CUDA_VISIBLE_DEVICES": str(self.bay_gpu), "TOKENIZERS_PARALLELISM": "false", "PYTHONUNBUFFERED": "1"}
        if self.hf.token:
            env["HF_TOKEN"] = self.hf.token
        try:
            p = subprocess.run([sys.executable, "-m", "sabha.bay", "run", "--spec", str(sp), "--inputs", str(ip), "--out", str(op)],
                               capture_output=True, text=True, timeout=self.run_timeout_s, cwd=str(APP), env=env)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"the bay run took longer than {self.run_timeout_s // 60} minutes"}, []
        summ = None
        for ln in reversed((p.stdout or "").strip().splitlines()):
            if ln.startswith("{"):
                summ = parse_json(ln)
                if summ:
                    break
        if not summ:
            errs = [ln for ln in (p.stderr or "").splitlines() if re.match(r"\w*(Error|Exception)\b", ln.strip())]
            summ = {"ok": False, "error": (errs[-1] if errs else (p.stderr or "")[-400:] or f"exit {p.returncode}")[:600]}
        rows = []
        if op.exists():
            rows = [json.loads(ln) for ln in open(op, encoding="utf-8") if ln.strip()]
        return summ, rows

    def _drop(self, repo: str) -> None:
        """Done with a model (turned down, or its job finished): on a small disk, delete its download so the next fits."""
        if disk_free(hf_cache_dir()) < TIGHT_DISK:
            freed = evict(repo)
            if freed:
                self.state.setdefault("evicted", []).append({"hf": repo, "gb": round(freed / 1e9, 2)})

    def _show(self, x: dict) -> str:
        if x.get("text") is not None:
            return str(x["text"])[:350]
        return Path(x.get("audio") or x.get("image") or "").name

    def trial(self, cand: dict, card: dict) -> tuple[dict | None, list[dict], dict]:
        """Brief, load, try, fix (twice at most). Returns (brief, rows from the run, bay summary) or (None, [], why)."""
        br = self.brief(cand, card)
        self.write_brief(cand, br)
        self.step(f"brief written for {cand['hf']} ({cand['engine']}): spec {json.dumps(br['spec'], ensure_ascii=False)[:300]}", "trial",
                  plan=br.get("plan"))
        whole = len(self.items) <= 60  # small jobs: the trial IS the run, unless the brief changes
        notes = []
        for attempt in range(3):
            items = self.items if whole else self.items[:self.trial_n]
            self.tick("trial")
            ex_in = [{**x, "id": "ex:" + str(x["id"])} for x in self.examples]
            summ, rows = self.bay(br["spec"], ex_in + items, f"{cand['hf'].replace('/', '__')}.{attempt}")
            ex_rows = [r for r in rows if str(r.get("id", "")).startswith("ex:")]
            rows = [r for r in rows if not str(r.get("id", "")).startswith("ex:")]
            self.tock("trial")
            rec = {"hf": cand["hf"], "attempt": attempt, "spec": br["spec"], "maps": br["maps"], "summary": summ}
            self.state["attempts"].append(rec)
            if not summ.get("ok") and not rows:
                err = str(summ.get("error") or summ.get("first_error") or "")
                self.step(f"{cand['hf']} could not run: {err[:300]}", "trial")
                if attempt >= 2:
                    return None, [], summ
                fx = self._fix_load(cand, br, err)  # a bad spec (a language code, a call argument) is fixable
                if not fx:
                    return None, [], summ
                notes.append(f"- attempt {attempt + 1} failed to run ({err[:160]}): {fx}")
                self.write_brief(cand, br, "\n".join(notes))
                continue
            finals = [finalize(r.get("raw"), self.task["output"], br["maps"]) for r in rows]
            empty = sum(1 for f in finals if f in (None, "", []))
            ex = self.example_check(ex_rows, br["maps"])
            rec["examples"] = {k: v for k, v in (ex or {}).items() if k != "detail"} or None
            if ex:
                self.ex_by_hf[cand["hf"]] = ex
            self.step(f"{cand['hf']} ran {len(rows)} inputs: load {summ.get('load_s')} s, {summ.get('per_item_s')} s per input, "
                      f"peak {summ.get('peak_mb')} MB, {summ.get('errors')} errors, {empty} answers it could not map"
                      + (f"; on the {ex['n']} examples with known answers: {ex['score_text']}" if ex else ""), "trial")
            show = "\n\n".join(f"INPUT {i + 1}: {self._show(x)}\nMODEL GAVE: {json.dumps(r.get('raw'), ensure_ascii=False)[:500]}\n"
                               f"AFTER MAPPING: {json.dumps(f, ensure_ascii=False)[:300]}"
                               for i, (x, r, f) in enumerate(zip(items[:4], rows[:4], finals[:4])))
            info = summ.get("info") or {}
            user = f"""You are reviewing the trial of the specialist you hired.
TASK: {self.task.get('brief')}
MUST COME BACK: {contract_text(self.task['output'])}
MODEL: {cand['hf']} (engine {cand['engine']}); what the box knows about it: {json.dumps(info, ensure_ascii=False, default=str)[:600]}
SPEC: {json.dumps(br['spec'], ensure_ascii=False)}
MAPS: {json.dumps(br['maps'], ensure_ascii=False)}
RESULT: {len(rows)} inputs, {summ.get('errors')} errors{(' (first: ' + str(summ.get('first_error'))[:200] + ')') if summ.get('first_error') else ''}, {empty} answers could not be mapped to what must come back.{(' ' + str(summ['info']['truncated']) + ' answers were CUT OFF at max_new_tokens=' + str(summ['info'].get('max_new_tokens')) + ': raise it (a "fix"), do not switch for that.') if (summ.get('info') or {}).get('truncated') else ''}

{show}
{('ON THE ' + str(ex['n']) + ' EXAMPLES WITH KNOWN ANSWERS: ' + ex['score_text'] + chr(10) + ex['detail'] + chr(10) + 'Trust this more than your own reading of the answers above: it is checked against the correct answers.' + chr(10)) if ex else ''}
Decide: "ok" (keep it), "fix" (same model, change the spec or the maps: the prompt, language codes, generation
length, label or type mapping), or "switch" (hire the next candidate).
Every model makes some mistakes, and you have no answer key: a few answers you would have given differently are
normal, so keep it ("ok"). Say "switch" only when it plainly cannot do this task: errors, empty or nonsense answers,
the wrong kind of output, the same answer for everything, or most answers clearly wrong.
Reply with JSON: {{"verdict": "ok|fix|switch", "why": "one or two sentences", "spec_changes": {{}}, "label_map": {{}}, "type_map": {{}}}}"""
            try:
                v = self.brain.json(SYSTEM, user, 900, step="trial-review")
            except RuntimeError as e:  # an unreadable review must not end the job: keep the model, say so
                v = {"verdict": "ok", "why": f"(the trial review could not be read, so the model was kept: {str(e)[:120]})"}
            verdict = str(v.get("verdict") or "ok").lower()
            if verdict not in ("ok", "fix", "switch"):
                verdict = "ok"
            cut = int((summ.get("info") or {}).get("truncated") or 0)
            # once per candidate: if the answers still run to the cap after one raise, the model is looping, not cut short
            # (seen: tiny_starcoder, a base model, rambled to 512, then 1024, then 2048)
            raised = any(a.get("hf") == cand["hf"] and a.get("forced_raise") for a in self.state["attempts"][:-1])
            if cut and verdict in ("switch", "ok") and attempt < 2 and not raised:
                rec["forced_raise"] = True  # cut-off answers are a length cap, not a bad model (the 9B
                cap = int((summ.get("info") or {}).get("max_new_tokens") or br["spec"].get("max_new_tokens") or 512)  # switched for it anyway)
                v = {**v, "verdict": "fix", "spec_changes": {**(v.get("spec_changes") or {}), "max_new_tokens": min(4096, cap * 2)},
                     "why": f"{cut} of {len(rows) + len(ex_rows)} answers were cut off at {cap} tokens: raising the cap to {min(4096, cap * 2)} "
                            f"before judging the model. (Review said: {str(v.get('why', ''))[:160]})"}
                verdict = "fix"
            rec["verdict"], rec["why"] = verdict, v.get("why", "")
            self.save()
            if verdict == "switch":
                self.step(f"switching away from {cand['hf']}: {v.get('why', '')}", "trial")
                if rows and summ.get("errors", 0) < len(rows):  # it did run: a bake-off can still pick it
                    self.tried.append({"cand": cand, "br": br, "rows": rows, "summ": summ, "whole": whole, "why": v.get("why", ""),
                                       "ex": (ex or {}).get("score")})
                return None, [], {"ok": False, "error": "the orchestrator switched: " + str(v.get("why", ""))}
            if verdict == "fix" and attempt < 2:
                ch = self._spec_changes(cand, v.get("spec_changes") or {})
                br["spec"].update(ch)
                for k in [k for k, v in ch.items() if v is None]:  # null = take this field out
                    br["spec"].pop(k, None)
                if v.get("label_map"):
                    br["maps"]["label_map"] = {**br["maps"]["label_map"], **v["label_map"]}
                if v.get("type_map"):
                    br["maps"]["type_map"] = {**br["maps"]["type_map"], **v["type_map"]}
                notes.append(f"- attempt {attempt + 1}: {v.get('why', '')} (spec changes {json.dumps(ch, ensure_ascii=False)})")
                self.write_brief(cand, br, "\n".join(notes))
                self.step(f"fixing the brief: {v.get('why', '')[:200]}", "trial")
                continue
            if not whole:  # the trial was a sample: now the whole job
                self.tick("run")
                summ, rows = self.bay(br["spec"], self.items, cand["hf"].replace("/", "__") + ".run")
                self.tock("run")
                if not rows:
                    return None, [], summ
            self.write_brief(cand, br, "\n".join(notes))
            return br, rows, summ
        return br, rows, summ

    def _spec_changes(self, cand: dict, ch: dict) -> dict:
        """Spec changes the orchestrator asked for; the engine may change only to one that fits the model's task tag."""
        if isinstance(ch.get("spec"), dict):  # the 9B sometimes nests its changes under "spec" (seen: mBART's src_lang)
            ch = {**ch["spec"], **{k: v for k, v in ch.items() if k != "spec"}}
        out = {k: v for k, v in ch.items() if k not in ("model", "engine")}
        tag = next((c.get("tag") for c in self.state.get("cards_brief", []) if c.get("hf") == cand["hf"]), None)
        if ch.get("engine") in ENGINE_NOTES and (tag is None or ch["engine"] in ENGINE_OF_TAG.get(tag, [])):
            out["engine"] = cand["engine"] = ch["engine"]
        return out

    def _fix_load(self, cand: dict, br: dict, err: str) -> str:
        user = f"""The specialist you hired failed to start or to run.
MODEL: {cand['hf']} (engine {cand['engine']})
SPEC: {json.dumps(br['spec'], ensure_ascii=False)}
ERROR: {err[:900]}

If a change to the spec fixes it (a wrong language code, a call argument this model does not take, a prompt field,
max_new_tokens, a different engine that fits its task: {', '.join(ENGINE_NOTES)}), give it. If the model itself
cannot run here (missing files, needs its own code, does not fit), say switch.
Reply with JSON: {{"verdict": "fix|switch", "why": "one sentence", "spec_changes": {{}}}}"""
        try:
            v = self.brain.json(SYSTEM, user, 500, step="load-fix")
        except RuntimeError:
            return ""
        if str(v.get("verdict")).lower() != "fix":
            return ""
        ch = self._spec_changes(cand, v.get("spec_changes") or {})
        drop = [k for k, val in ch.items() if val is None]
        for k in drop:
            br["spec"].pop(k, None)
        br["spec"].update({k: val for k, val in ch.items() if val is not None})
        self.step(f"fixing the spec after the failure: {v.get('why', '')[:200]} {json.dumps(ch, ensure_ascii=False)[:200]}", "trial")
        return f"{v.get('why', '')} (spec changes {json.dumps(ch, ensure_ascii=False)})"

    # ------------------------------------------------------------ 7 + 8 run and review

    def review(self, cand: dict, br: dict, rows: list[dict], summ: dict) -> dict:
        self.tick("review")
        finals = {r["id"]: finalize(r.get("raw"), self.task["output"], br["maps"]) for r in rows}
        byid = {x["id"]: x for x in self.items}
        sample = "\n\n".join(f"INPUT: {self._show(byid.get(i, {}))}\nANSWER: {json.dumps(f, ensure_ascii=False)[:300]}"
                             for i, f in list(finals.items())[:8])
        empty = sum(1 for f in finals.values() if f in (None, "", []))
        user = f"""You are back. Your specialist finished the job; review its work for the owner.
TASK: {self.task.get('brief')}
SPECIALIST: {cand['hf']} ({cand['engine']}), hired because: {cand.get('why', '')}
{('ON THE EXAMPLES WITH KNOWN ANSWERS: ' + self.ex_by_hf[cand['hf']]['score_text'] + chr(10) + self.ex_by_hf[cand['hf']]['detail'][:1500] + chr(10) + 'Ground your review in this: claim only what the examples and answers show.' + chr(10)) if cand['hf'] in self.ex_by_hf else 'There were no examples with known answers: say plainly that you cannot be sure the answers are right.' + chr(10)}RUN: {len(rows)} inputs, {summ.get('per_item_s')} s per input, load {summ.get('load_s')} s, peak GPU {summ.get('peak_mb')} MB,
{summ.get('errors')} errors, {empty} empty answers.
SOME ANSWERS:
{sample}

Reply with JSON: {{"summary": "two sentences for the owner: what was done and how well",
  "quality": "what looks right, what looks wrong, with examples from above",
  "confidence": "high|medium|low", "next_time": "what you would change"}}"""
        try:
            rv = self.brain.json(SYSTEM, user, 900, step="review")
        except RuntimeError as e:
            rv = {"summary": "", "quality": f"(the review failed: {e})", "confidence": "low", "next_time": ""}
        self.tock("review")
        return {"finals": finals, "review": rv, "empty": empty}

    def run(self) -> dict:
        t0 = time.time()
        try:
            p = self.profile()
            kept = self.search(p)
            if not kept:
                self.step("no model on Hugging Face fits this task and this box", "failed")
                return self.state
            cards = self.read(kept)
            byid = {c["hf"]: c for c in cards}
            shortlist = self.choose(cards)
            for rnd in range(2):
                for cand in shortlist:
                    br, rows, summ = self.trial(cand, byid[cand["hf"]])
                    if br is None:
                        self._drop(cand["hf"])
                        continue
                    return self._finish(cand, br, rows, summ, t0)
                if rnd or (self.tried and self._fallback_ok()):
                    break
                # none of the first three could do it: hire from the rest of the pool before settling for a bad one
                done = {a["hf"] for a in self.state["attempts"]}
                rest = [c for c in cards if c["hf"] not in done]
                if not rest:
                    break
                self.step(f"none of the first {len(done)} could do it; choosing again from the other {len(rest)} candidates", "briefing")
                self.state["shortlist_round1"] = self.state.get("shortlist")
                shortlist = self.choose(rest)
            if self.tried and self._fallback_ok():  # every candidate was turned down, but some ran: the best of them still does the job
                t = self.bakeoff()
                cand, br, rows, summ = t["cand"], t["br"], t["rows"], t["summ"]
                if not t["whole"]:
                    self.tick("run")
                    summ, rows = self.bay(br["spec"], self.items, cand["hf"].replace("/", "__") + ".run")
                    self.tock("run")
                if rows:
                    return self._finish(cand, br, rows, summ, t0)
            self.state["timing"]["total"] = round(time.time() - t0, 1)
            self.write_report()
            self.step("no candidate could do the job (see attempts)", "failed")
        except Exception as e:  # noqa: BLE001
            self.state["error"] = f"{type(e).__name__}: {e}"
            self.state["timing"]["total"] = round(time.time() - t0, 1)
            self.step(f"failed: {type(e).__name__}: {e}", "failed")
        return self.state

    def _finish(self, cand: dict, br: dict, rows: list[dict], summ: dict, t0: float) -> dict:
        self.step(f"{cand['hf']} did the job: reviewing", "reviewing")
        rv = self.review(cand, br, rows, summ)
        with open(self.dir / "outputs.jsonl", "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({"id": r["id"], "answer": rv["finals"].get(r["id"]), "raw": r.get("raw"), "err": r.get("err")},
                                   ensure_ascii=False, default=str) + "\n")
        self.state.update(hired=cand, spec=br["spec"], maps=br["maps"], run=summ, review=rv["review"], empty=rv["empty"])
        self.state["timing"]["total"] = round(time.time() - t0, 1)
        self.write_report()
        self._drop(cand["hf"])
        self.step(f"done: {rv['review'].get('summary', '')[:240]}", "done")
        return self.state

    def _fallback_ok(self) -> bool:
        """A turned-down candidate may still do the job, unless the examples with known answers show it plainly cannot
        (seen: t5-base, which only knows German, French and Romanian, was hired for Hindi at 0.2% agreement)."""
        scored = [t["ex"] for t in self.tried if t.get("ex") is not None]
        if len(scored) < len(self.tried):  # some were not scored (code, or no examples): taste decides
            return True
        return max(scored) >= 0.3

    def bakeoff(self) -> dict:
        """All candidates were turned down. Show their answers side by side on the same inputs; the orchestrator picks."""
        if len(self.tried) == 1:
            self.step(f"every candidate was turned down; {self.tried[0]['cand']['hf']} is the only one that ran, so it does the job", "trial")
            return self.tried[0]
        scored = [t for t in self.tried if t.get("ex") is not None]
        if scored and len(scored) == len(self.tried):  # known answers decide, not taste
            pick = max(scored, key=lambda t: t["ex"])
            why = "best on the examples with known answers: " + ", ".join(f"{t['cand']['hf']} {t['ex']:.0%}" for t in scored)
            pick["cand"] = {**pick["cand"], "why": f"bake-off winner ({why}); first chosen because: {pick['cand'].get('why', '')}"}
            self.state["bakeoff"] = {"tried": [t["cand"]["hf"] for t in self.tried], "best": pick["cand"]["hf"], "why": why}
            self.step(f"bake-off: {pick['cand']['hf']} wins ({why})", "trial")
            return pick
        out, lines = self.task["output"], []
        for i, x in enumerate(self.items[:6]):
            lines.append(f"INPUT {i + 1}: {self._show(x)}")
            for j, t in enumerate(self.tried):
                row = next((r for r in t["rows"] if r["id"] == x["id"]), None)
                ans = finalize(row.get("raw"), out, t["br"]["maps"]) if row else None
                lines.append(f"  {chr(65 + j)} ({t['cand']['hf']}): {json.dumps(ans, ensure_ascii=False)[:220]}")
        objections = "\n".join(f"  {chr(65 + j)} {t['cand']['hf']}: {t['why'][:200]}" for j, t in enumerate(self.tried))
        user = f"""You turned down every candidate, but the work still has to be done and no model is perfect. Pick the best
of the ones you tried by comparing their answers side by side on the same inputs.
TASK: {self.task.get('brief')}
MUST COME BACK: {contract_text(out)}

{chr(10).join(lines)}

Your objections when you turned them down:
{objections}

Reply with JSON: {{"best": "owner/name", "why": "one or two sentences"}}"""
        try:
            v = self.brain.json(SYSTEM, user, 400, step="bakeoff")
        except RuntimeError:
            v = {}
        pick = next((t for t in self.tried if t["cand"]["hf"] == str(v.get("best") or "").strip()), self.tried[0])
        pick["cand"] = {**pick["cand"], "why": f"bake-off winner: {v.get('why', '') or 'the first that ran'} (first chosen because: {pick['cand'].get('why', '')})"}
        self.state["bakeoff"] = {"tried": [t["cand"]["hf"] for t in self.tried], "best": pick["cand"]["hf"], "why": v.get("why", "")}
        self.step(f"bake-off between {', '.join(t['cand']['hf'] for t in self.tried)}: {pick['cand']['hf']} wins ({str(v.get('why', ''))[:160]})", "trial")
        return pick

    def finals(self) -> dict:
        out = {}
        p = self.dir / "outputs.jsonl"
        if p.exists():
            for ln in open(p, encoding="utf-8"):
                r = json.loads(ln)
                out[r["id"]] = r.get("answer")
        return out

    # ------------------------------------------------------------ the report and the roster

    def write_report(self, extra: str = "") -> None:
        s, h = self.state, self.state.get("hired") or {}
        se, rv, run = s.get("search") or {}, s.get("review") or {}, s.get("run") or {}
        md = [f"# {s.get('title')}", "", f"**Task:** {s.get('brief')}", ""]
        if h:
            md += [f"**Hired:** [{h['hf']}](https://huggingface.co/{h['hf']}) as `{h['engine']}`", "", f"**Why:** {h.get('why', '')}", "",
                   f"**Review:** {rv.get('summary', '')}", "", f"**Confidence:** {rv.get('confidence', '')}", ""]
        else:
            md += ["**No specialist could do it.**", ""]
        md += ["## How it searched", "",
               f"- {se.get('searches', 0)} Hugging Face searches ({s.get('hf_calls', 0)} API calls in all), {se.get('models_seen', 0)} models seen, "
               f"{se.get('models_fit', 0)} fit the task and a T4",
               f"- first round phrases: {', '.join(se.get('queries') or [])}",
               f"- second round (its own idea: {se.get('round2_why', '')}): {', '.join(se.get('queries_round2') or [])}",
               "- shortlist: " + " > ".join(x["hf"] for x in s.get("shortlist") or []), ""]
        if s.get("bakeoff"):
            bo = s["bakeoff"]
            md += [f"Every candidate was turned down in its trial; a side-by-side bake-off of {', '.join(bo['tried'])} picked "
                   f"{bo['best']}: {bo['why']}", ""]
        if s.get("passed_over"):
            md += ["Passed over:", ""] + [f"- {x.get('hf')}: {x.get('why')}" for x in s["passed_over"][:6] if isinstance(x, dict)] + [""]
        md += ["## Attempts", ""]
        for a in s.get("attempts") or []:
            sm = a.get("summary") or {}
            md.append(f"- {a['hf']} try {a['attempt'] + 1}: " + (f"{sm.get('n')} inputs, {sm.get('per_item_s')} s each, load {sm.get('load_s')} s, "
                      f"peak {sm.get('peak_mb')} MB" if sm.get("n") else f"failed: {sm.get('error', '')[:200]}")
                      + (f" -> {a.get('verdict')}: {a.get('why', '')}" if a.get("verdict") else ""))
        if rv:
            md += ["", "## Review", "", str(rv.get("quality", "")), "", f"Next time: {rv.get('next_time', '')}"]
        t = s.get("timing") or {}
        md += ["", "## Time", "", "- " + ", ".join(f"{k} {v} s" for k, v in t.items()),
               f"- orchestrator: {s.get('orchestrator', {}).get('calls')} calls, {s.get('orchestrator', {}).get('seconds')} s",
               f"- specialist: load {run.get('load_s')} s, {run.get('per_item_s')} s per input, peak {run.get('peak_mb')} MB on {run.get('device')}"]
        if extra:
            md += ["", extra]
        self._w("report.md", "\n".join(md) + "\n")
        self.save()

    def roster_hint(self) -> str:
        r = roster_load(self.dir.parent)
        kind = (self.task.get("output") or {}).get("kind")
        same = [x for x in r if x.get("kind") == kind][-6:]
        if not same:
            return ""
        return ("SPECIALISTS HIRED BEFORE FOR SIMILAR OUTPUTS (consider them too, if they are among the candidates or clearly fit):\n"
                + "\n".join(f"  {x['hf']} for \"{x['title']}\"" + (f" (scored {x['score']})" if x.get("score") is not None else "") for x in same))


def roster_load(home: Path) -> list[dict]:
    try:
        return json.loads((Path(home) / "roster.json").read_text("utf-8"))
    except (OSError, ValueError):
        return []


def roster_add(home: Path, job: Job, score=None) -> None:
    h = job.state.get("hired")
    if not h:
        return
    r = [x for x in roster_load(home) if x.get("title") != job.state.get("title")]
    r.append({"title": job.state.get("title"), "brief": job.state.get("brief"), "kind": (job.task.get("output") or {}).get("kind"),
              "hf": h["hf"], "engine": h["engine"], "spec": job.state.get("spec"), "maps": job.state.get("maps"), "score": score,
              "job": job.id, "t": _now()})
    (Path(home) / "roster.json").write_text(json.dumps(r[-200:], ensure_ascii=False, indent=1), "utf-8")
