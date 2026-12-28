"""Which models this box can serve, and the switch that serves them (PROTOCOL.md section 11).

The app's Models panel shows the GPUs, a curated catalog with a fit verdict per model for THIS hardware
(fits / tight / too big / GPU too old), live Hugging Face search for anything else, and presets per box.
"Use" writes <data>/run/layout.json; the box supervisor (sabha/box.py) sees the change within seconds,
stops the old server for that role, downloads the new weights, starts vLLM and re-registers the model.
The research agents and the crew reach models by role (deep, reader), so nothing else changes.

Fit, per server: weights / TP + the KV cache of one full-length request + overhead <= GPU memory * share.
Every number here is an estimate from file sizes and config.json; vLLM has the last word (the boot strip
shows its log line if it refuses).

Two engines, picked from the hardware (host_info + presets): vLLM on GPUs of compute 7.5 or newer (T4, L4,
A100, H100), and Ollama (GGUF, prebuilt CUDA and CPU builds) where vLLM cannot run: Kaggle's P100 (compute
6.0) and sessions with no GPU at all (Colab and Kaggle TPU or CPU runtimes). SABHA_ENGINE=ollama forces
Ollama on any GPU; SABHA_FORCE_CPU=1 (read by the box) ignores the GPUs.

Measured repo sizes (Hugging Face API from a Kaggle box, 2026-11-17) are in CATALOG. Search results get
their size from the safetensors metadata (element counts per dtype) and their KV size from config.json.
"""
from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from .util import ApiError

HF_API = "https://huggingface.co/api/"
GIB = 2 ** 30
UA = {"User-Agent": "sabha-box/1"}
PORTS = {"deep": 8001, "reader": 8002, "m3": 8003, "m4": 8004, "m5": 8005, "m6": 8006, "m7": 8007, "m8": 8008}
DTYPE_BYTES = {"F64": 8, "I64": 8, "F32": 4, "I32": 4, "U32": 4, "BF16": 2, "F16": 2, "I16": 2, "U16": 2,
               "F8_E4M3": 1, "F8_E5M2": 1, "I8": 1, "U8": 1, "BOOL": 1}
LLM_TAGS = {"text-generation", "image-text-to-text", "text2text-generation", "conversational", "any-to-any", "visual-question-answering"}
NOT_LLM_LIBS = {"diffusers", "sentence-transformers", "timm", "open_clip", "speechbrain", "pyannote-audio", "nemo"}
BAD_REPO = re.compile(r"gguf|mlx|exl2|exl3|nvfp4|-onnx|openvino|tiny-random|\bbnb\b|bnb-4bit|-4bit-mlx", re.I)

# family -> serving flags. Parsers only where they are known to work (an unknown parser name stops vLLM).
FAMILIES = {
    "qwen3.5": {"tool_parser": "qwen3_xml", "reasoning_parser": "qwen3", "mm": True, "no_think": True},
    "qwen3": {"tool_parser": "hermes", "reasoning_parser": "qwen3", "mm": False, "no_think": True},
    "qwen2.5": {"tool_parser": "hermes", "reasoning_parser": "", "mm": False, "no_think": False},
    "gemma4": {"tool_parser": "", "reasoning_parser": "", "mm": True, "no_think": False},
    "llama3": {"tool_parser": "llama3_json", "reasoning_parser": "", "mm": False, "no_think": False},
    "mistral": {"tool_parser": "mistral", "reasoning_parser": "", "mm": False, "no_think": False},
    "gpt-oss": {"tool_parser": "", "reasoning_parser": "", "mm": False, "no_think": False},
    "glm": {"tool_parser": "", "reasoning_parser": "", "mm": False, "no_think": False},
    "other": {"tool_parser": "hermes", "reasoning_parser": "", "mm": False, "no_think": False},
}

# id, label, family, weights GiB (files), KV KiB per token (fp16), min compute capability x10, max context, note
# (KV = 2 x layers x KV heads x head dim x 2 bytes: Qwen3 14B 40x8x128 -> 160 KiB, Qwen2.5 14B 48x8x128 -> 192 KiB)
CATALOG = [
    ("Qwen/Qwen3.5-0.8B", "Qwen3.5 0.8B", "qwen3.5", 1.6, 24, 75, 32768, "tiny and fast; too weak for agent work"),
    ("Qwen/Qwen3.5-2B", "Qwen3.5 2B", "qwen3.5", 4.2, 24, 75, 32768, "fast triage; weak as an agent"),
    ("Qwen/Qwen3.5-4B", "Qwen3.5 4B", "qwen3.5", 8.7, 32, 75, 32768, "the default reader: reads papers fast"),
    ("cyankiwi/Qwen3.5-4B-AWQ-4bit", "Qwen3.5 4B (4-bit)", "qwen3.5", 3.8, 32, 75, 32768, "compact 4-bit reader: pairs with 9B on one L4"),
    ("cyankiwi/Qwen3.5-9B-AWQ-4bit", "Qwen3.5 9B (4-bit)", "qwen3.5", 8.4, 32, 75, 32768, "default on T4 (2x on Kaggle 2x T4)"),
    ("Qwen/Qwen3.5-9B", "Qwen3.5 9B", "qwen3.5", 18.0, 32, 75, 32768, "full precision 9B: better than 4-bit, needs 20+ GB"),
    ("Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", "Qwen2.5 Coder 14B (4-bit)", "qwen2.5", 9.3, 192, 75, 32768,
     "dedicated 14B code specialist; fits on one T4 or L4"),
    ("Qwen/Qwen3-14B-AWQ", "Qwen3 14B (4-bit)", "qwen3", 9.3, 160, 75, 32768,
     "strong 14B architect & reasoner; default on L4 (32k)"),
    ("Qwen/Qwen3-30B-A3B-GPTQ-Int4", "Qwen3 30B-A3B MoE (4-bit)", "qwen3", 15.8, 96, 75, 32768,
     "30B MoE (3B active): big brain at 3B speed; fits on one L4"),
    ("cyankiwi/Qwen3-30B-A3B-Instruct-2507-AWQ-4bit", "Qwen3 30B-A3B 2507 (4-bit)", "qwen3", 16.9, 96, 75, 32768,
     "updated 2507 30B MoE (3B active) AWQ; fits on one L4"),
    ("cyankiwi/Qwen3-Coder-30B-A3B-Instruct-AWQ-4bit", "Qwen3 Coder 30B-A3B (4-bit)", "qwen3", 16.9, 96, 75, 32768,
     "30B coding MoE (3B active) AWQ; fits on one L4"),
    ("cyankiwi/Qwen3.5-27B-AWQ-4bit", "Qwen3.5 27B (4-bit)", "qwen3.5", 18.7, 64, 75, 32768,
     "strong 27B model across both GPUs via TP=2"),
    ("Qwen/Qwen3.5-27B-GPTQ-Int4", "Qwen3.5 27B (GPTQ 4-bit)", "qwen3.5", 28.2, 64, 80, 32768, "official 4-bit 27B"),
    ("Qwen/Qwen3.5-27B-FP8", "Qwen3.5 27B (FP8)", "qwen3.5", 28.7, 64, 80, 32768, "near full quality at half the memory"),
    ("Qwen/Qwen3.5-27B", "Qwen3.5 27B", "qwen3.5", 51.7, 64, 80, 32768, "full precision; scored 7/7 on our agent probes"),
    ("cyankiwi/Qwen3.5-35B-A3B-AWQ-4bit", "Qwen3.5 35B-A3B MoE (4-bit)", "qwen3.5", 22.8, 40, 75, 32768,
     "mixture of experts: 35B knowledge, 3B speed"),
    ("Qwen/Qwen3.5-35B-A3B", "Qwen3.5 35B-A3B MoE", "qwen3.5", 67.0, 40, 80, 32768, "full precision MoE, fast for its size"),
    ("Qwen/Qwen3.5-122B-A10B-GPTQ-Int4", "Qwen3.5 122B-A10B MoE (4-bit)", "qwen3.5", 73.4, 96, 80, 32768,
     "experimental: needs two 80 GB GPUs"),
    ("google/gemma-4-E2B-it", "Gemma 4 E2B", "gemma4", 9.5, 40, 75, 32768, "small Gemma"),
    ("google/gemma-4-E4B-it", "Gemma 4 E4B", "gemma4", 14.9, 48, 80, 32768, "mid Gemma"),
    ("google/gemma-4-12b-it", "Gemma 4 12B", "gemma4", 22.3, 96, 80, 32768, "strong agent in our probes (6/7)"),
    ("google/gemma-4-26B-A4B-it", "Gemma 4 26B-A4B MoE", "gemma4", 48.1, 96, 80, 32768, "MoE Gemma"),
    ("google/gemma-4-31B-it", "Gemma 4 31B", "gemma4", 58.3, 128, 80, 32768, "the biggest dense Gemma"),
    ("openai/gpt-oss-20b", "gpt-oss 20B", "gpt-oss", 13.8, 48, 80, 32768, "OpenAI open weights (MXFP4); Ampere or newer"),
    ("openai/gpt-oss-120b", "gpt-oss 120B", "gpt-oss", 65.3, 72, 80, 32768, "needs one 80 GB GPU"),
    ("cyankiwi/GLM-4.7-Flash-AWQ-4bit", "GLM-4.7 Flash (4-bit)", "glm", 18.8, 48, 80, 32768, "Zhipu MoE, 4-bit"),
    ("zai-org/GLM-4.7-Flash", "GLM-4.7 Flash", "glm", 58.2, 48, 80, 32768, "Zhipu MoE, full precision"),
    ("nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16", "Nemotron 3 Nano 30B-A3B", "other", 58.8, 24, 80, 32768,
     "NVIDIA hybrid MoE; experimental here"),
    ("microsoft/phi-4", "Phi-4 14B", "other", 27.3, 200, 80, 16384, "Microsoft 14B"),
    ("stelterlab/Mistral-Small-24B-Instruct-2501-AWQ", "Mistral Small 24B (4-bit)", "mistral", 13.3, 160, 75, 32768,
     "Mistral 24B, 4-bit"),
    ("casperhansen/llama-3.3-70b-instruct-awq", "Llama 3.3 70B (4-bit)", "llama3", 37.0, 320, 80, 32768,
     "Meta 70B; needs 48+ GB (an A100 80 GB)"),
]


def family_of(hf: str, arch: str = "") -> str:
    s = f"{hf} {arch}".lower()
    if "qwen3.5" in s or "qwen3_5" in s or "qwen3next" in s:
        return "qwen3.5"
    if "qwen3" in s:
        return "qwen3"
    if "qwen2.5" in s or "qwen2" in s:
        return "qwen2.5"
    if "gemma-4" in s or "gemma4" in s:
        return "gemma4"
    if "llama" in s:
        return "llama3"
    if "mistral" in s or "devstral" in s:
        return "mistral"
    if "gpt-oss" in s or "gptoss" in s:
        return "gpt-oss"
    if "glm" in s:
        return "glm"
    return "other"


def gpu_sm(name: str) -> int:
    """Compute capability x10 from the GPU's name (what vLLM kernels care about)."""
    n = name.upper()
    for key, sm in (("B200", 100), ("B100", 100), ("GB200", 100), ("BLACKWELL", 120), ("RTX 50", 120), ("H200", 90), ("H100", 90),
                    ("L40", 89), ("L4", 89), ("RTX 6000 ADA", 89), ("RTX 40", 89), ("A100", 80), ("A800", 80), ("A10", 86),
                    ("A40", 86), ("A6000", 86), ("RTX 30", 86), ("T4", 75), ("RTX 20", 75), ("V100", 70), ("P100", 60), ("P4", 61)):
        if key in n:
            return sm
    return 80


def entry(hf: str) -> dict | None:
    for row in CATALOG:
        if row[0].lower() == hf.lower():
            return _row(row)
    return None


def _row(row) -> dict:
    hf, label, fam, gib, kv, sm, ctx, note = row
    return {"hf": hf, "label": label, "family": fam, "weights_gib": gib, "kv_kib": kv, "min_sm": sm, "max_ctx": ctx,
            "note": note, "curated": True}


# ---------------------------------------------------------------- Ollama and the host

# tag, label, family, size GiB (Ollama registry, 4-bit GGUF), KV KiB per token (f16), max context.
# Sizes measured from the registry manifests on 2026-12-13. Qwen3.5 keeps a KV cache in one layer of four
# (the rest are linear attention), so its long contexts are cheap.
OLLAMA = [
    ("qwen3.5:0.8b", "Qwen3.5 0.8B", "qwen3.5", 1.2, 24, 32768),
    ("qwen3.5:2b", "Qwen3.5 2B", "qwen3.5", 2.5, 24, 32768),
    ("qwen3.5:4b", "Qwen3.5 4B", "qwen3.5", 3.1, 32, 32768),
    ("qwen3.5:9b", "Qwen3.5 9B", "qwen3.5", 6.1, 32, 32768),
    ("qwen3:14b", "Qwen3 14B", "qwen3", 8.6, 160, 32768),
    ("qwen2.5-coder:14b", "Qwen2.5 Coder 14B", "qwen2.5", 8.4, 192, 32768),
    ("qwen3.5:27b", "Qwen3.5 27B", "qwen3.5", 16.3, 64, 32768),
    ("qwen3.5:35b-a3b", "Qwen3.5 35B-A3B MoE", "qwen3.5", 20.6, 40, 32768),
]
OLLAMA_BY_TAG = {r[0]: r for r in OLLAMA}
OLLAMA_PORT_NOTE = "Ollama serves it at the role's port, model name = the role"


def host_info(gpus: list[dict] | None = None) -> dict:
    """Where this box runs and what it has besides GPUs: platform (colab | kaggle | other), accelerator
    (gpu | tpu | cpu), system RAM, CPU cores and free disk. Read from /proc and the environment, so it is
    right on the box itself (the hub and the supervisor both run there)."""
    env = os.environ
    ram = 0.0
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram = int(line.split()[1]) / 2**20
                    break
    except OSError:
        pass
    try:
        cores = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cores = os.cpu_count() or 1
    # The environment first: a stray /kaggle/working folder (any script can make one) proves nothing.
    if any(k.startswith("KAGGLE_") for k in env):
        platform = "kaggle"
    elif any(k.startswith("COLAB_") for k in env):
        platform = "colab"
    elif os.path.isdir("/kaggle/input") and not os.path.isdir("/content"):
        platform = "kaggle"
    elif os.path.isdir("/content/sample_data"):
        platform = "colab"
    else:
        platform = "other"
    tpu = (any(k.startswith("TPU_") for k in env) or "COLAB_TPU_ADDR" in env or "XRT_TPU_CONFIG" in env
           or os.path.exists("/dev/accel0") or bool(glob.glob("/dev/vfio/[0-9]*")))
    disk = 0.0
    for d in ("/kaggle/working", "/content", os.path.expanduser("~")):
        if os.path.isdir(d):
            try:
                st = os.statvfs(d)
                disk = st.f_bavail * st.f_frsize / 2**30
            except (AttributeError, OSError):
                pass
            break
    accel = "gpu" if gpus else ("tpu" if tpu else "cpu")
    return {"platform": platform, "accel": accel, "ram_gb": round(ram, 1), "cores": cores, "disk_gb": round(disk)}


def ollama_server(role: str, tag: str, gpus: list[dict], host: dict, ctx_want: int = 32768) -> dict:
    """One layout.json entry served by Ollama: on the given GPUs, or on the CPU when gpus is empty."""
    _tag, label, fam_id, gib, kv, max_ctx = OLLAMA_BY_TAG[tag]
    fam = FAMILIES.get(fam_id, FAMILIES["other"])
    if gpus:
        budget = sum(g["mem_mb"] for g in gpus) / 1024 * 0.92
        where = " + ".join(f"GPU {g['index']}" for g in gpus)
    else:  # the CPU: leave room for the hub, the tools and the page cache
        budget = max(0.0, host.get("ram_gb", 0) * 0.62 - 1.5)
        where = f"the CPU ({host.get('cores', '?')} cores, {host.get('ram_gb', 0):.0f} GB RAM)"
    over = 0.8 + 0.05 * gib
    ctx = min(ctx_want, max_ctx)
    while ctx > 8192 and gib + over + kv * ctx / 2**20 > budget:
        ctx //= 2
    need = gib + over + kv * ctx / 2**20
    fits = "yes" if need * 1.15 <= budget else ("tight" if need <= budget else "no")
    why = (f"{gib:.1f} GB of 4-bit weights on {where}, {max(budget - need, 0):.1f} GB to spare at {ctx // 1024}k context"
           if fits != "no" else f"too big: needs about {need:.0f} GB, {where} has about {budget:.0f} GB for models")
    return {"role": role, "engine": "ollama", "hf": tag, "name": f"{label} ({role})", "label": f"{label} (Ollama)",
            "family": fam_id, "gpus": [g["index"] for g in gpus], "tp": 1, "port": PORTS.get(role, 8003), "util": 0.9,
            "ctx": int(ctx), "seqs": 4, "dtype": "gguf", "tool_parser": "", "reasoning_parser": "", "mm": False,
            "no_think": fam["no_think"], "weights_gib": gib, "fits": fits, "why": why}


def _ollama_presets(gpus: list[dict], host: dict) -> list[dict]:
    """Ready layouts served by Ollama: Kaggle's P100 (vLLM has no kernels for compute 6.0), a forced
    SABHA_ENGINE=ollama, and sessions with no GPU (Colab or Kaggle TPU and CPU runtimes)."""
    out = []

    def lay(title, why, servers):
        out.append({"id": re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-"), "title": title, "why": why,
                    "engine": "ollama", "servers": servers})

    if gpus:
        g0 = [gpus[0]]
        if len(gpus) >= 2:
            lay("Dual 9B (Ollama)", "Two Qwen3.5 9B servers, one per GPU, for the deep and reader agents in parallel",
                [ollama_server("deep", "qwen3.5:9b", g0, host), ollama_server("reader", "qwen3.5:9b", [gpus[1]], host)])
        lay("Single GPU 9B (Ollama)", "Qwen3.5 9B (4-bit GGUF) serves every role with 32k context",
            [ollama_server("deep", "qwen3.5:9b", g0, host)])
        lay("Architect 14B (Ollama)", "Qwen3 14B (4-bit GGUF) serves every role: stronger reasoning, shorter context",
            [ollama_server("deep", "qwen3:14b", g0, host, 16384)])
        lay("Coder 14B (Ollama)", "Qwen2.5 Coder 14B (4-bit GGUF) serves every role: the code specialist",
            [ollama_server("deep", "qwen2.5-coder:14b", g0, host, 16384)])
        lay("Fast 4B (Ollama)", "Qwen3.5 4B serves every role: about twice as fast, weaker on hard tasks",
            [ollama_server("deep", "qwen3.5:4b", g0, host)])
        return out
    ram, cores = host.get("ram_gb", 0), host.get("cores", 1)
    big = ram >= 96 and cores >= 32  # TPU VMs (Colab v5e/v6e, Kaggle v5e-8 / v3-8) have huge RAM and many cores
    if big:
        lay("Big CPU MoE (default)", "Qwen3.5 35B-A3B on the CPU: 35B of knowledge, only 3B active per token, so the "
            "TPU VM's many cores run it at a usable speed (the TPU itself needs JAX, not these servers)",
            [ollama_server("deep", "qwen3.5:35b-a3b", [], host, 16384)])
        lay("CPU 9B", "Qwen3.5 9B on the CPU: dense, steadier, a little slower",
            [ollama_server("deep", "qwen3.5:9b", [], host, 16384)])
    if ram >= 24:
        lay("CPU 4B" + ("" if big else " (default)"), "Qwen3.5 4B on the CPU: the best speed and quality balance without a GPU",
            [ollama_server("deep", "qwen3.5:4b", [], host, 16384)])
    lay("CPU 2B" + ("" if ram >= 24 else " (default)"), "Qwen3.5 2B on the CPU: answers in seconds on 2 cores; fine for chat, weak as an agent",
        [ollama_server("deep", "qwen3.5:2b", [], host, 16384)])
    lay("CPU 0.8B", "Qwen3.5 0.8B on the CPU: the fastest, for quick replies only",
        [ollama_server("deep", "qwen3.5:0.8b", [], host, 16384)])
    if not big and ram >= 12:
        lay("CPU 9B (slow)", "Qwen3.5 9B on the CPU: the strongest that fits, a few words per second",
            [ollama_server("deep", "qwen3.5:9b", [], host, 8192)])
    return out


# ---------------------------------------------------------------- fit


def plan_for(m: dict, gpus: list[dict], share: float = 1.0, ctx_want: int = 32768) -> dict:
    """The best way to serve model m on these GPUs: one GPU, or tensor-parallel over all of them.
    share: the fraction of each GPU this server may use (two servers can split one big GPU)."""
    if not gpus:
        return {"fits": "no", "why": "no GPU on this box"}
    sm = min(gpu_sm(g["name"]) for g in gpus)
    if sm < m.get("min_sm", 75):
        return {"fits": "no", "why": f"needs a newer GPU than {gpus[0]['name']} (compute {m['min_sm'] / 10:.1f}+)"}
    best = None
    for tp in sorted({1, len(gpus)} | ({2} if len(gpus) >= 2 else set())):
        use = gpus[:tp]
        mem = min(g["mem_mb"] for g in use) / 1024
        util = round((0.90 if mem < 20 else 0.92) * share, 3)  # a T4 at 0.92 left vLLM no room for its warm-up; L4+ 22+ GB handles 0.92 cleanly
        w = m["weights_gib"] / tp
        overhead = 1.5 + 0.015 * w + (0.4 if tp > 1 else 0)  # activations + CUDA graphs, roughly flat in model size
        free = mem * util - w - overhead
        # Ada Lovelace / Hopper+ (SM >= 89: L4, L40, H100, Blackwell) natively support FP8 KV cache -> 2x KV capacity!
        fp8_kv = sm >= 89
        kv_tok = (m.get("kv_kib", 64) * (0.5 if fp8_kv else 1.0)) / tp / (1024 * 1024)  # GiB per token on each GPU
        ctx = min(ctx_want, max(ctx_want, m.get("max_ctx", 32768)) if ctx_want > 32768 else m.get("max_ctx", 32768))
        while ctx > 8192 and free < kv_tok * ctx * 1.5:
            ctx //= 2
        if free <= 0 or free < kv_tok * ctx * 1.05:
            verdict = "no"
        elif free >= kv_tok * ctx * 1.85 and ctx >= ctx_want:
            verdict = "yes"
        else:
            verdict = "tight"
        p = {"fits": verdict, "tp": tp, "gpus": [g["index"] for g in use], "util": util, "ctx": int(ctx),
             "kv_dtype": "fp8" if fp8_kv else "",
             "free_gib": round(free, 1), "per_gpu_gib": round(w, 1),
             "why": (f"{m['weights_gib']:.0f} GB of weights" + (f" over {tp} GPUs" if tp > 1 else "") +
                     f", {max(free, 0):.0f} GB left for {'FP8 ' if fp8_kv else ''}KV cache on each GPU")}
        rank = {"yes": 2, "tight": 1, "no": 0}[verdict]
        if best is None or rank > best[0] or (rank == best[0] and rank > 0 and tp < best[1]["tp"]):
            best = (rank, p)
    if best[0] == 0:
        total = sum(g["mem_mb"] for g in gpus) / 1024
        best[1]["why"] = f"too big: {m['weights_gib']:.0f} GB of weights, this box has {total:.0f} GB of GPU memory"
    return best[1]


def engine_for(gpus: list[dict]) -> str:
    """vllm on GPUs of compute 7.5+, ollama on older GPUs (Kaggle P100), no GPU, or SABHA_ENGINE=ollama."""
    if not gpus or min(gpu_sm(g["name"]) for g in gpus) < 75 or os.environ.get("SABHA_ENGINE", "").strip().lower() == "ollama":
        return "ollama"
    return "vllm"


def presets(gpus: list[dict], host: dict | None = None) -> list[dict]:
    """Ready layouts for this hardware, best first. Each is a list of servers (role, model, plan).

    Colab and Kaggle combinations: Colab T4 (free), L4, A100 40 GB, A100 80 GB / H100 and the 96 GB RTX PRO
    6000 go to vLLM; Kaggle 2x T4 to vLLM (one model per GPU); Kaggle P100 to Ollama on the GPU; Colab and
    Kaggle TPU or CPU runtimes to Ollama on the CPU, sized by RAM and cores."""
    host = host or host_info(gpus)
    if engine_for(gpus) == "ollama":
        return [p for p in _ollama_presets(gpus, host) if _worst(p) != "no"]
    sm = min(gpu_sm(g["name"]) for g in gpus)
    mem = min(g["mem_mb"] for g in gpus) / 1024
    n = len(gpus)
    out = []

    def lay(title, why, servers):
        out.append({"id": re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-"), "title": title, "why": why, "servers": servers})

    if n >= 2 and mem < 30:  # Kaggle 2x T4 (or 2x L4)
        lay("Dual 9B (default)", "Two Qwen3.5 9B (4-bit) servers, one per GPU: full 9B quality for both deep and reader agents in parallel, single download",
            [("deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 1.0), ("reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[1]["index"]], 1.0)])
        lay("Strong 27B", "Qwen3.5 27B (4-bit) across both GPUs (TP=2): deeper code & multi-pass reasoning, serves both agents concurrently",
            [("deep", "cyankiwi/Qwen3.5-27B-AWQ-4bit", [g["index"] for g in gpus[:2]], 1.0)])
        lay("Dual 14B (Coder + Architect)", "Qwen3 14B (4-bit) on GPU 0 + Qwen2.5 Coder 14B (4-bit) on GPU 1: two dedicated 14B models in parallel",
            [("deep", "Qwen/Qwen3-14B-AWQ", [gpus[0]["index"]], 1.0), ("reader", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", [gpus[1]["index"]], 1.0)])
        lay("Balanced 9B + 4B", "Qwen3.5 9B (4-bit) deep + Qwen3.5 4B reader, one per GPU: fastest throughput for long literature runs",
            [("deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 1.0), ("reader", "Qwen/Qwen3.5-4B", [gpus[1]["index"]], 1.0)])
        lay("4× Small Swarm (2B)", "Four Qwen3.5 2B servers packed 2 per GPU: high-parallel multi-agent workflows & fast loops",
            [("deep", "Qwen/Qwen3.5-2B", [gpus[0]["index"]], 0.49), ("reader", "Qwen/Qwen3.5-2B", [gpus[1]["index"]], 0.49),
             ("m3", "Qwen/Qwen3.5-2B", [gpus[0]["index"]], 0.49), ("m4", "Qwen/Qwen3.5-2B", [gpus[1]["index"]], 0.49)])
    elif mem >= 70:  # A100 80 GB / H100
        lay("Big (default)", "Qwen3.5 27B in full precision serves every role: 7/7 on our agent probes",
            [("deep", "Qwen/Qwen3.5-27B", [gpus[0]["index"]], 1.0)])
        lay("Big and a fast reader", "Qwen3.5 27B for thinking and Qwen3.5 9B (4-bit) for reading, two servers on one GPU",
            [("deep", "Qwen/Qwen3.5-27B", [gpus[0]["index"]], 0.80), ("reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 0.19)])
        lay("Fast MoE", "Qwen3.5 35B-A3B in full precision serves every role",
            [("deep", "Qwen/Qwen3.5-35B-A3B", [gpus[0]["index"]], 1.0)])
        if sm >= 80:
            lay("gpt-oss 120B", "OpenAI's open 120B model serves every role",
                [("deep", "openai/gpt-oss-120b", [gpus[0]["index"]], 1.0)])
        lay("Llama 3.3 70B", "Meta 70B (4-bit) serves every role",
            [("deep", "casperhansen/llama-3.3-70b-instruct-awq", [gpus[0]["index"]], 1.0)])
    elif mem >= 35:  # A100 40 GB / A6000 / L40
        lay("Strong (default)", "Qwen3.5 27B (4-bit) serves every role", [("deep", "cyankiwi/Qwen3.5-27B-AWQ-4bit", [gpus[0]["index"]], 1.0)])
        lay("Strong and a fast reader", "Qwen3.5 27B (4-bit) for thinking and Qwen3.5 9B (4-bit) for reading, two servers on one GPU",
            [("deep", "cyankiwi/Qwen3.5-27B-AWQ-4bit", [gpus[0]["index"]], 0.64), ("reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 0.35)])
        lay("Fast MoE", "Qwen3.5 35B-A3B (4-bit) serves every role",
            [("deep", "cyankiwi/Qwen3.5-35B-A3B-AWQ-4bit", [gpus[0]["index"]], 1.0)])
        if sm >= 80:
            lay("gpt-oss 20B", "OpenAI's open 20B model serves every role", [("deep", "openai/gpt-oss-20b", [gpus[0]["index"]], 1.0)])
    elif mem >= 20:  # Colab L4 (22.5 GB) / A10G 24 GB
        _yarn_64k = json.dumps({"rope_parameters": {"rope_type": "yarn", "factor": 2.0, "original_max_position_embeddings": 32768, "rope_theta": 1000000}})
        lay("Architect 14B (default)", "Qwen3 14B (4-bit) with FP8 KV cache (2x capacity) & 32k context (~10 GB KV headroom on L4)",
            [("deep", "Qwen/Qwen3-14B-AWQ", [gpus[0]["index"]], 1.0)])
        lay("Architect 14B · 64k Long-Ctx", "Qwen3 14B (4-bit) + FP8 KV + YaRN 2x + 12 GB RAM KV offload: full 64k context on one L4",
            [("deep", "Qwen/Qwen3-14B-AWQ", [gpus[0]["index"]], 1.0, {"ctx_want": 65536, "hf_overrides": _yarn_64k, "kv_offload_gb": 12})])
        lay("Qwen3.5 9B · 128k Ultra-Ctx", "Qwen3.5 9B (4-bit) hybrid DeltaNet + FP8 KV + 12 GB RAM offload: 128k native context (only ~2 GB KV!)",
            [("deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 1.0, {"ctx_want": 131072, "kv_offload_gb": 12})])
        lay("Qwen3 30B-A3B MoE", "Qwen3 30B-A3B (4-bit GPTQ) + FP8 KV: 30B total knowledge with 3B active speed on one L4 (32k context)",
            [("deep", "Qwen/Qwen3-30B-A3B-GPTQ-Int4", [gpus[0]["index"]], 1.0)])
        lay("Qwen3 Coder 30B-A3B", "Qwen3 Coder 30B-A3B (4-bit AWQ) + FP8 KV: dedicated 30B MoE code specialist on one L4",
            [("deep", "cyankiwi/Qwen3-Coder-30B-A3B-Instruct-AWQ-4bit", [gpus[0]["index"]], 1.0)])
        lay("Qwen3 30B-A3B 2507", "Qwen3 30B-A3B Instruct 2507 (4-bit AWQ) + FP8 KV: upgraded 30B MoE on one L4",
            [("deep", "cyankiwi/Qwen3-30B-A3B-Instruct-2507-AWQ-4bit", [gpus[0]["index"]], 1.0)])
        lay("Mistral Small 24B", "Mistral Small 24B (4-bit AWQ) + FP8 KV: strong 24B dense model with 32k context on L4",
            [("deep", "stelterlab/Mistral-Small-24B-Instruct-2501-AWQ", [gpus[0]["index"]], 1.0)])
        lay("Dual 9B + 4B (Parallel)", "Qwen3.5 9B (4-bit) deep + Qwen3.5 4B (4-bit) reader running side-by-side on one L4: fast Codex + instant doubts",
            [("deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 0.62), ("reader", "cyankiwi/Qwen3.5-4B-AWQ-4bit", [gpus[0]["index"]], 0.36)])
        if sm >= 80:
            lay("gpt-oss 20B", "OpenAI's open 20B model (MXFP4) serves every role: an L4 runs it natively",
                [("deep", "openai/gpt-oss-20b", [gpus[0]["index"]], 1.0)])
        lay("Coder 14B", "Qwen2.5 Coder 14B (4-bit) + FP8 KV with 32k context: dedicated dense code specialist",
            [("deep", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", [gpus[0]["index"]], 1.0)])
        lay("Full 9B", "Qwen3.5 9B in full FP16/BF16 precision (zero quantization loss)",
            [("deep", "Qwen/Qwen3.5-9B", [gpus[0]["index"]], 1.0)])
        lay("Fast 9B (Long Ctx)", "Qwen3.5 9B (4-bit) with massive KV cache concurrency & fastest boot",
            [("deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 1.0)])
    else:  # one T4 (Colab free) or any other 15-16 GB card vLLM supports
        lay("Single GPU (default)", "Qwen3.5 9B (4-bit) serves every role with 32k context: the best quality one T4 holds",
            [("deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", [gpus[0]["index"]], 1.0)])
        lay("Architect 14B", "Qwen3 14B (4-bit) serves every role: stronger planning and reasoning, shorter context",
            [("deep", "Qwen/Qwen3-14B-AWQ", [gpus[0]["index"]], 1.0)])
        lay("Coder 14B", "Qwen2.5 Coder 14B (4-bit) serves every role: the code specialist",
            [("deep", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", [gpus[0]["index"]], 1.0)])
        lay("Fast 4B", "Qwen3.5 4B serves every role: about twice as fast, weaker on hard tasks",
            [("deep", "Qwen/Qwen3.5-4B", [gpus[0]["index"]], 1.0)])
        lay("Pair 2B + 2B", "Two Qwen3.5 2B servers share the T4: a deep and a reader agent answer at the same time",
            [("deep", "Qwen/Qwen3.5-2B", [gpus[0]["index"]], 0.49), ("reader", "Qwen/Qwen3.5-2B", [gpus[0]["index"]], 0.49)])
    by_index = {g["index"]: g for g in gpus}
    for p in out:
        servers = []
        for item in p["servers"]:
            role, hf, idx, share = item[:4]
            opts = item[4] if len(item) > 4 else {}
            m = entry(hf)
            plan = plan_for(m, [by_index[i] for i in idx], share, ctx_want=int(opts.get("ctx_want", 32768)))
            srv = server(role, m, plan, gpus)
            if opts.get("hf_overrides"):
                srv["hf_overrides"] = opts["hf_overrides"]
            if opts.get("kv_offload_gb"):
                srv["kv_offload_gb"] = int(opts["kv_offload_gb"])
            servers.append(srv)
        p["servers"] = servers
        p["fits"] = _worst(p)
        p["engine"] = "vllm"
    return [p for p in out if p["fits"] != "no"]


def _worst(p: dict) -> str:
    p["fits"] = min((s["fits"] for s in p["servers"]), key=lambda v: {"yes": 2, "tight": 1, "no": 0}[v])
    return p["fits"]


def fleet_presets(nodes: list[dict]) -> list[dict]:
    """Build fleet-wide default presets spanning ALL online boxes (2x, 3x, 4x+ Colab T4s or mixed Kaggle/Colab).

    Each node is {"id": "local"|bid, "label": str, "platform": str, "up": bool, "gpus": [{"index", "name", "mem_mb"}]}.
    Returns a ranked list of multi-box presets with exact per-node/per-GPU server assignments.
    """
    slots: list[dict] = []
    up_nodes = [n for n in (nodes or []) if n.get("up", True) and (n.get("gpus") or [])]
    for n in up_nodes:
        for g in n.get("gpus") or []:
            if int(g.get("mem_mb") or 0) >= 14000:
                slots.append({"box_id": n["id"], "box_label": n.get("label") or n["id"], "gpu": g})
    k = len(slots)
    n_boxes = len(up_nodes)
    if k == 0:
        return []
    total_vram = round(sum(int(s["gpu"].get("mem_mb") or 0) for s in slots) / 1024)

    def _assign(slot: dict, role: str, hf: str, share: float = 1.0) -> dict | None:
        m = entry(hf)
        if not m:
            return None
        g = slot["gpu"]
        pl = plan_for(m, [g], share)
        if pl["fits"] == "no":
            return None
        srv = server(role, m, pl, [g])
        return {
            "box_id": slot["box_id"],
            "box_label": slot["box_label"],
            "gpu_index": g["index"],
            "gpu_name": g.get("name") or "GPU",
            "role": role,
            "hf": m["hf"],
            "label": m["label"],
            "ctx": srv["ctx"],
            "util": srv["util"],
            "weights_gib": m["weights_gib"],
            "server": srv,
        }

    def _pack_preset(pid: str, title: str, task: str, badge: str, why: str, specs: list[tuple[int, str, str, float]]) -> dict | None:
        items = []
        for idx, role, hf, share in specs:
            a = _assign(slots[idx], role, hf, share)
            if a is None:
                return None
            items.append(a)
        return {
            "id": pid,
            "title": title,
            "task": task,
            "badge": badge,
            "why": why,
            "total_gpus": k,
            "boxes_used": len({x["box_id"] for x in items}),
            "total_vram_gb": total_vram,
            "assignments": items,
        }

    out: list[dict] = []

    def add(p: dict | None) -> None:
        if p:
            out.append(p)

    if k == 1:
        if total_vram >= 20:
            add(_pack_preset(
                "fleet-l4-14b", "Architect 14B (L4 Default)", "General", f"1 L4 · {total_vram} GB",
                "Qwen3 14B (4-bit) with 32k context & ~10 GB KV headroom on your 22.5 GB L4.",
                [(0, "deep", "Qwen/Qwen3-14B-AWQ", 1.0)],
            ))
            add(_pack_preset(
                "fleet-l4-30b-moe", "Qwen3 30B-A3B MoE", "Big Brain", f"30B MoE · {total_vram} GB",
                "Qwen3 30B-A3B (4-bit GPTQ): 30B knowledge at 3B active speed on one L4.",
                [(0, "deep", "Qwen/Qwen3-30B-A3B-GPTQ-Int4", 1.0)],
            ))
            add(_pack_preset(
                "fleet-l4-coder-30b", "Qwen3 Coder 30B-A3B", "Coding", f"30B Coder · {total_vram} GB",
                "Dedicated 30B coding MoE (4-bit AWQ) for deep Code Codex & debugging on L4.",
                [(0, "deep", "cyankiwi/Qwen3-Coder-30B-A3B-Instruct-AWQ-4bit", 1.0)],
            ))
            add(_pack_preset(
                "fleet-l4-mistral-24b", "Mistral Small 24B", "General", f"24B Dense · {total_vram} GB",
                "Mistral Small 24B (4-bit AWQ) dense model with ~5.7 GB KV headroom on L4.",
                [(0, "deep", "stelterlab/Mistral-Small-24B-Instruct-2501-AWQ", 1.0)],
            ))
            add(_pack_preset(
                "fleet-l4-dual-9b-4b", "Dual 9B + 4B (Parallel)", "Parallel", f"2 servers · {total_vram} GB",
                "Qwen3.5 9B (deep) + Qwen3.5 4B (reader) packed on one L4 for instant doubts while Codex runs.",
                [(0, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 0.62), (0, "reader", "cyankiwi/Qwen3.5-4B-AWQ-4bit", 0.36)],
            ))
        add(_pack_preset(
            "fleet-single-9b", "Single 9B" + ("" if total_vram >= 20 else " (Default)"), "General", f"1 GPU · {total_vram} GB",
            "Qwen3.5 9B (4-bit) — fast boot & huge context concurrency. Add a 2nd GPU box to unlock Dual pools!",
            [(0, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0)],
        ))
        add(_pack_preset(
            "fleet-single-coder14b", "Coder 14B Solo", "Coding", f"1 GPU · {total_vram} GB",
            "Qwen2.5 Coder 14B (4-bit) dedicated to code review, debugging & Code Codex.",
            [(0, "deep", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", 1.0)],
        ))
        add(_pack_preset(
            "fleet-single-2x2b", "2× Fast Swarm (2B)", "Fast Swarm", f"2 servers · {total_vram} GB",
            "Two Qwen3.5 2B servers packed onto one GPU (deep + reader in parallel).",
            [(0, "deep", "Qwen/Qwen3.5-2B", 0.49), (0, "reader", "Qwen/Qwen3.5-2B", 0.49)],
        ))
        return out

    if k == 2:
        add(_pack_preset(
            "fleet-dual-9b", "Dual 9B Pool (Default)", "General", f"2 GPUs · {total_vram} GB · {n_boxes} boxes",
            "Full Kaggle 2× T4 parity across your pooled GPUs: Qwen3.5 9B (deep) + Qwen3.5 9B (reader) in parallel.",
            [(0, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0), (1, "reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0)],
        ))
        add(_pack_preset(
            "fleet-dual-14b", "Dual 14B (Architect + Coder)", "Coding", f"2× 14B · {total_vram} GB",
            "Qwen3 14B (4-bit) for architecture & reasoning + Qwen2.5 Coder 14B (4-bit) for coding & audits.",
            [(0, "deep", "Qwen/Qwen3-14B-AWQ", 1.0), (1, "reader", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", 1.0)],
        ))
        add(_pack_preset(
            "fleet-research-duo", "Research Duo (9B + 4B)", "Deep Research", f"2 GPUs · {total_vram} GB",
            "Qwen3.5 9B (deep) paired with a fast Qwen3.5 4B (reader) for rapid multi-wave paper synthesis.",
            [(0, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0), (1, "reader", "Qwen/Qwen3.5-4B", 1.0)],
        ))
        add(_pack_preset(
            "fleet-small-swarm", "4× Small Agent Swarm (2B)", "Fast Swarm", f"4 servers · {total_vram} GB",
            "Four parallel Qwen3.5 2B servers (2 packed per T4) for fast multi-agent plays & high fan-out.",
            [(0, "deep", "Qwen/Qwen3.5-2B", 0.49), (0, "m3", "Qwen/Qwen3.5-2B", 0.49),
             (1, "reader", "Qwen/Qwen3.5-2B", 0.49), (1, "m4", "Qwen/Qwen3.5-2B", 0.49)],
        ))
        return out

    if k == 3:
        add(_pack_preset(
            "fleet-triple-9b", "Triple 9B High-Throughput (Default)", "General", f"3 GPUs · {total_vram} GB · {n_boxes} boxes",
            "2× Qwen3.5 9B (deep pool with failover) + 1× Qwen3.5 9B (reader) across 3 pooled GPUs.",
            [(0, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0),
             (1, "reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0),
             (2, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0)],
        ))
        add(_pack_preset(
            "fleet-tri-specialist", "Tri-Specialist Studio (14B + Coder 14B + 9B)", "Coding", f"3 specialists · {total_vram} GB",
            "Qwen3 14B Architect (deep) + Qwen2.5 Coder 14B (reader) + Qwen3.5 9B fast wingman (deep pool).",
            [(0, "deep", "Qwen/Qwen3-14B-AWQ", 1.0),
             (1, "reader", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", 1.0),
             (2, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0)],
        ))
        add(_pack_preset(
            "fleet-research-turbo", "Research Turbo (9B + 2× 4B)", "Deep Research", f"3 GPUs · {total_vram} GB",
            "Qwen3.5 9B deep synthesizer backed by two parallel Qwen3.5 4B paper readers.",
            [(0, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0),
             (1, "reader", "Qwen/Qwen3.5-4B", 1.0),
             (2, "reader", "Qwen/Qwen3.5-4B", 1.0)],
        ))
        add(_pack_preset(
            "fleet-small-swarm", "6× Small Agent Swarm (2B)", "Fast Swarm", f"6 servers · {total_vram} GB",
            "Six parallel Qwen3.5 2B servers (2 per T4 across all 3 boxes) for massive parallel agent plays.",
            [(0, "deep", "Qwen/Qwen3.5-2B", 0.49), (0, "m3", "Qwen/Qwen3.5-2B", 0.49),
             (1, "reader", "Qwen/Qwen3.5-2B", 0.49), (1, "m4", "Qwen/Qwen3.5-2B", 0.49),
             (2, "deep", "Qwen/Qwen3.5-2B", 0.49), (2, "reader", "Qwen/Qwen3.5-2B", 0.49)],
        ))
        return out

    # k >= 4: scales cleanly to 4, 5, 6+ Colab/Kaggle accounts!
    deep_n = (k + 1) // 2
    reader_n = k - deep_n
    specs_9b = [(i, "deep" if i % 2 == 0 else "reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0) for i in range(k)]
    add(_pack_preset(
        "fleet-scale-9b", f"{k}× 9B Balanced Fleet (Default)", "General",
        f"{k} GPUs · {total_vram} GB · {n_boxes} boxes",
        f"{deep_n}× Qwen3.5 9B (deep) + {reader_n}× Qwen3.5 9B (reader) load-balanced with automatic failover.",
        specs_9b,
    ))
    specs_council = [
        (0, "deep", "Qwen/Qwen3-14B-AWQ", 1.0),
        (1, "reader", "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", 1.0),
        (2, "deep", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0),
        (3, "reader", "Qwen/Qwen3.5-4B", 1.0),
    ] + [(i, "deep" if i % 2 == 0 else "reader", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 1.0) for i in range(4, k)]
    add(_pack_preset(
        "fleet-specialist-council", f"Full Specialist Council ({k} GPUs)", "Multi-Agent Play",
        f"14B + Coder + 9B + 4B · {total_vram} GB",
        "Architect 14B + Coder 14B + Reasoning 9B + Fast 4B Scout across your pooled boxes.",
        specs_council,
    ))
    specs_14b = [(i, "deep" if i % 2 == 0 else "reader",
                  "Qwen/Qwen3-14B-AWQ" if i % 2 == 0 else "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", 1.0) for i in range(k)]
    add(_pack_preset(
        "fleet-heavy-14b", f"{k}× 14B Coding & Reasoning Pool", "Coding",
        f"{k}× 14B · {total_vram} GB",
        f"{deep_n}× Qwen3 14B (deep) + {reader_n}× Qwen2.5 Coder 14B (reader) for heavy engineering workloads.",
        specs_14b,
    ))
    specs_swarm = []
    for i in range(k):
        specs_swarm.append((i, "deep" if i % 2 == 0 else "reader", "Qwen/Qwen3.5-2B", 0.49))
        specs_swarm.append((i, "reader" if i % 2 == 0 else "deep", "Qwen/Qwen3.5-2B", 0.49))
    add(_pack_preset(
        "fleet-small-swarm", f"{2 * k}× Mega Agent Swarm (2B)", "Fast Swarm",
        f"{2 * k} servers · {total_vram} GB",
        f"Two Qwen3.5 2B servers per GPU across all {k} GPUs ({2 * k} concurrent agent servers).",
        specs_swarm,
    ))
    return out


def server(role: str, m: dict, plan: dict, gpus: list[dict]) -> dict:
    """One entry of layout.json: everything serve.sh needs."""
    fam = FAMILIES.get(m.get("family") or "other", FAMILIES["other"])
    sm = min((gpu_sm(g["name"]) for g in gpus), default=80)
    return {"role": role, "engine": "vllm", "hf": m["hf"], "name": f"{m['label']} ({role})", "label": m["label"], "family": m.get("family"),
            "gpus": plan.get("gpus") or [], "tp": plan.get("tp", 1), "port": PORTS.get(role, 8003),
            "util": plan.get("util", 0.9), "ctx": plan.get("ctx", 16384), "seqs": 8 if plan.get("ctx", 0) >= 16384 else 6,
            "dtype": "float16" if sm < 80 else "auto", "kv_dtype": plan.get("kv_dtype", ""),
            "hf_overrides": plan.get("hf_overrides", ""), "kv_offload_gb": int(plan.get("kv_offload_gb") or 0),
            "tool_parser": fam["tool_parser"],
            "reasoning_parser": fam["reasoning_parser"], "mm": fam["mm"], "no_think": fam["no_think"],
            "weights_gib": m["weights_gib"], "fits": plan.get("fits", "no"), "why": plan.get("why", "")}


# ---------------------------------------------------------------- Hugging Face lookups (blocking: call in a thread)

_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


def _get(url: str, ttl: float = 900):
    with _lock:
        hit = _cache.get(url)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ApiError(404 if e.code in (401, 404) else 502, f"Hugging Face answered HTTP {e.code} for this model") from None
    except Exception as e:
        raise ApiError(502, f"Hugging Face is not reachable from the box ({type(e).__name__})") from None
    with _lock:
        _cache[url] = (time.time(), d)
    return d


def _bytes(st: dict) -> float:
    return sum(n * DTYPE_BYTES.get(k, 2) for k, n in ((st or {}).get("parameters") or {}).items())


def _kv_kib(cfg: dict) -> float:
    c = cfg.get("text_config") or cfg.get("llm_config") or cfg
    layers = int(c.get("num_hidden_layers") or 32)
    heads = int(c.get("num_attention_heads") or 32)
    kv = int(c.get("num_key_value_heads") or heads)
    hd = int(c.get("head_dim") or (int(c.get("hidden_size") or 4096) // max(heads, 1)))
    full = layers
    lt = c.get("layer_types")
    if isinstance(lt, list) and lt:
        full = sum(1 for x in lt if "full" in str(x) or str(x) == "attention") or layers
    elif c.get("full_attention_interval"):
        full = max(layers // int(c["full_attention_interval"]), 1)
    if c.get("kv_lora_rank"):  # MLA (DeepSeek-style): a compressed cache
        return layers * (int(c["kv_lora_rank"]) + int(c.get("qk_rope_head_dim") or 64)) * 2 / 1024
    return 2 * full * kv * hd * 2 / 1024


def lookup(hf: str) -> dict:
    """A model card for any Hugging Face repo: size from the safetensors metadata, KV per token from config.json."""
    hf = hf.strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9][\w.\-]*/[\w.\-]+", hf):
        raise ApiError(400, "a model id looks like owner/name, for example Qwen/Qwen3.5-9B")
    cur = entry(hf)
    if cur:
        return cur
    info = _get(HF_API + f"models/{urllib.parse.quote(hf, safe='/')}?expand[]=safetensors&expand[]=config&expand[]=pipeline_tag"
                "&expand[]=gated&expand[]=downloads&expand[]=library_name")
    # vLLM serves language models. A pasted id skips search's tag filter, so check here: a diffusers image model
    # (Stable Diffusion) was accepted once, downloaded 18 GB and could never start.
    tag, lib = info.get("pipeline_tag") or "", info.get("library_name") or ""
    if lib in NOT_LLM_LIBS or (tag and tag not in LLM_TAGS):
        kind = tag or lib
        raise ApiError(400, f"{hf} is {'an' if kind[:1] in 'aeiou' else 'a'} {kind} model. Sabha serves language models with vLLM (text generation, "
                            "or image-text-to-text chat models), so it cannot load this one.")
    if info.get("gated"):
        gated = True
    else:
        gated = False
    size = _bytes(info.get("safetensors") or {}) / GIB
    if size <= 0:
        raise ApiError(400, "this repo has no safetensors weights vLLM can load (GGUF, MLX and ONNX repos are not supported)")
    cfg = info.get("config") or {}
    try:  # the API's config is a summary; the file has the numbers
        cfg = _get(f"https://huggingface.co/{hf}/resolve/main/config.json", ttl=3600) or cfg
    except ApiError:
        pass
    arch = " ".join(cfg.get("architectures") or [])
    if not arch:
        raise ApiError(400, f"{hf} has no config.json naming a model architecture, so vLLM cannot load it")
    quant =(cfg.get("quantization_config") or (cfg.get("text_config") or {}).get("quantization_config") or {}).get("quant_method", "")
    min_sm = 80 if str(quant).lower() in ("fp8", "mxfp4", "compressed-tensors") and "awq" not in hf.lower() else 75
    if str(quant).lower() in ("nvfp4", "modelopt_fp4"):
        min_sm = 100
    c = cfg.get("text_config") or cfg
    # GPT-2 / BigCode name it n_positions, others max_sequence_length / seq_length / n_ctx (seen live: a GPTBigCode model
    # with n_positions 8192 was given 16384 and vLLM refused to start it, again and again)
    max_ctx = int(next((c.get(k) for k in ("max_position_embeddings", "n_positions", "max_sequence_length", "seq_length", "n_ctx",
                                           "max_seq_len") if isinstance(c.get(k), int) and c.get(k) > 0), 32768))
    return {"hf": hf, "label": hf.split("/")[-1], "family": family_of(hf, arch), "weights_gib": round(size * 1.02, 1),
            "kv_kib": round(_kv_kib(cfg), 1), "min_sm": min_sm, "max_ctx": min(max_ctx, 131072),
            "note": f"{info.get('pipeline_tag') or 'model'}, {int(info.get('downloads') or 0):,} downloads"
                    + (", gated: needs your HF token and accepted terms" if gated else "") + (f", {quant}" if quant else ""),
            "curated": False, "gated": gated}


def search(q: str, limit: int = 20) -> list[dict]:
    q = " ".join(q.split())[:80]
    if len(q) < 2:
        return []
    out, seen = [], set()
    for tag in ("text-generation", "image-text-to-text"):
        url = HF_API + "models?" + urllib.parse.urlencode({"search": q, "sort": "downloads", "direction": "-1", "limit": str(limit),
                                                            "filter": tag}) + "&expand[]=safetensors&expand[]=downloads&expand[]=gated"
        for r in _get(url, ttl=600) or []:
            rid = r.get("id") or ""
            if rid in seen or BAD_REPO.search(rid):
                continue
            size = _bytes(r.get("safetensors") or {}) / GIB
            if size <= 0.2:
                continue
            seen.add(rid)
            cur = entry(rid)
            out.append(cur or {"hf": rid, "label": rid.split("/")[-1], "family": family_of(rid), "weights_gib": round(size * 1.02, 1),
                               "kv_kib": 64.0, "min_sm": 75, "max_ctx": 32768, "curated": False, "gated": bool(r.get("gated")),
                               "note": f"{int(r.get('downloads') or 0):,} downloads" + (", gated" if r.get("gated") else ""),
                               "downloads": int(r.get("downloads") or 0)})
    out.sort(key=lambda m: -(m.get("downloads") or 10 ** 9 if m.get("curated") else m.get("downloads") or 0))
    return out[:limit]


# ---------------------------------------------------------------- Skydive (llama.cpp + Holo4 GGUF)

SKYDIVE_PORT = 8090
SKYDIVE_MODELS = {
    "holo4-27b": {
        "name": "holo4-27b",
        "repo": "Hcompany/Holo4-27B-GGUF",
        "file": "q4_k_m.gguf",
        "mmproj": "mmproj.f16.gguf",
        "label": "Holo4 27B (Q4_K_M)",
        "weights_gib": 16.6,
        "ctx": 32768,
    },
    "holo4-35b-a3b": {
        "name": "holo4-35b-a3b",
        "repo": "Hcompany/Holo4-35B-A3B-GGUF",
        "file": "q4_k_m.gguf",
        "mmproj": "mmproj.f16.gguf",
        "label": "Holo4 35B-A3B (Q4_K_M)",
        "weights_gib": 20.7,
        "ctx": 32768,
    },
    "holo-3.1-9b": {
        "name": "holo-3.1-9b",
        "repo": "mradermacher/Holo-3.1-9B-GGUF",
        "file": "Holo-3.1-9B.Q8_0.gguf",
        "mmproj": "Holo-3.1-9B.mmproj-f16.gguf",
        "label": "Holo 3.1 9B (Q8_0)",
        "weights_gib": 9.8,
        "ctx": 32768,
    },
}
_SKYDIVE_ALIASES = {
    "holo4-27b": "holo4-27b",
    "27b": "holo4-27b",
    "holo4-35b-a3b": "holo4-35b-a3b",
    "35b-a3b": "holo4-35b-a3b",
    "35b": "holo4-35b-a3b",
    "holo-3.1-9b": "holo-3.1-9b",
    "holo3.1-9b": "holo-3.1-9b",
    "9b": "holo-3.1-9b",
}


def skydive_model_spec(
    gpus: list[dict],
    model_opt: str = "",
    repo: str = "",
    file: str = "",
    mmproj: str = "",
) -> dict:
    """Choose the Skydive GGUF + mmproj pair for these GPUs and optional overrides."""
    opt = (model_opt or "").strip().lower()
    if opt in _SKYDIVE_ALIASES:
        key = _SKYDIVE_ALIASES[opt]
    elif len(gpus) == 1 and int(gpus[0].get("mem_mb") or 0) < 20000:
        # Single 15-16 GB GPU (Colab T4): 27B Q4 does not fit, default to Holo-3.1-9B Q8_0.
        key = "holo-3.1-9b"
    else:
        key = "holo4-27b"
    spec = dict(SKYDIVE_MODELS[key])
    if repo and repo.strip():
        spec["repo"] = repo.strip()
        if opt not in _SKYDIVE_ALIASES:
            slug = re.sub(r"[^A-Za-z0-9._-]+", "-", spec["repo"].split("/")[-1]).strip("-").lower()
            spec["name"] = slug or "custom"
            spec["label"] = spec["repo"].split("/")[-1]
    if file and file.strip():
        spec["file"] = file.strip()
    if mmproj and mmproj.strip():
        spec["mmproj"] = mmproj.strip()
    return spec


def skydive_preset(
    gpus: list[dict],
    model_opt: str = "",
    repo: str = "",
    file: str = "",
    mmproj: str = "",
) -> dict:
    """Exclusive llama.cpp preset for Sabha Skydive (never mixed with normal vLLM presets)."""
    spec = skydive_model_spec(gpus, model_opt=model_opt, repo=repo, file=file, mmproj=mmproj)
    use = list(gpus[:2]) if len(gpus) >= 2 else list(gpus)
    fits = "yes" if use else "no"
    where = ", ".join(f"GPU {g['index']}" for g in use) or "no GPU"
    srv = {
        "role": "holo4",
        "engine": "llamacpp",
        "hf": spec["repo"],
        "file": spec["file"],
        "mmproj": spec["mmproj"],
        "model_dir": spec["name"],
        "name": "Holo4 (Skydive)",
        "label": spec["label"],
        "family": "holo4",
        "gpus": [g["index"] for g in use],
        "tp": len(use) or 1,
        "port": SKYDIVE_PORT,
        "util": 0.95,
        "ctx": spec["ctx"],
        "seqs": 1,
        "dtype": "gguf",
        "tool_parser": "",
        "reasoning_parser": "deepseek",
        "mm": True,
        "no_think": False,
        "weights_gib": spec["weights_gib"],
        "fits": fits,
        "why": f"{spec['label']} via llama.cpp on {where}",
    }
    return {
        "id": "skydive",
        "title": "Skydive (Holo4)",
        "engine": "llamacpp",
        "why": "Computer-use model served by llama.cpp for Sabha Skydive",
        "fits": fits,
        "servers": [srv],
    }

