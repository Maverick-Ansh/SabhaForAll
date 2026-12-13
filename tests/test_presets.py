"""Every Colab and Kaggle hardware combination gets a default that fits, on the engine that runs there.

    python tests/test_presets.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from sabha import catalog  # noqa: E402

T4 = {"name": "Tesla T4", "mem_mb": 15360}
L4 = {"name": "NVIDIA L4", "mem_mb": 23034}
A100_40 = {"name": "NVIDIA A100-SXM4-40GB", "mem_mb": 40960}
A100_80 = {"name": "NVIDIA A100-SXM4-80GB", "mem_mb": 81920}
H100 = {"name": "NVIDIA H100 80GB HBM3", "mem_mb": 81559}
G4 = {"name": "NVIDIA RTX PRO 6000 Blackwell Server Edition", "mem_mb": 97887}
P100 = {"name": "Tesla P100-PCIE-16GB", "mem_mb": 16384}


def gp(*cards):
    return [{**c, "index": i} for i, c in enumerate(cards)]


def host(platform, ram, cores):
    return {"platform": platform, "ram_gb": ram, "cores": cores, "disk_gb": 100}


# name, gpus, host, engine, default model, min context of the default
COMBOS = [
    ("Colab free: 1x T4", gp(T4), host("colab", 12.7, 2), "vllm", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 32768),
    ("Colab: L4", gp(L4), host("colab", 53, 8), "vllm", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 32768),
    ("Colab: A100 40 GB", gp(A100_40), host("colab", 83, 12), "vllm", "cyankiwi/Qwen3.5-27B-AWQ-4bit", 32768),
    ("Colab: A100 80 GB", gp(A100_80), host("colab", 167, 12), "vllm", "Qwen/Qwen3.5-27B", 32768),
    ("Colab: H100", gp(H100), host("colab", 167, 12), "vllm", "Qwen/Qwen3.5-27B", 32768),
    ("Colab: RTX PRO 6000", gp(G4), host("colab", 167, 12), "vllm", "Qwen/Qwen3.5-27B", 32768),
    ("Kaggle: 2x T4", gp(T4, T4), host("kaggle", 31, 4), "vllm", "cyankiwi/Qwen3.5-9B-AWQ-4bit", 32768),
    ("Kaggle: P100", gp(P100), host("kaggle", 31, 4), "ollama", "qwen3.5:9b", 32768),
    ("Colab: CPU", [], host("colab", 12.7, 2), "ollama", "qwen3.5:2b", 16384),
    ("Colab: CPU High-RAM", [], host("colab", 51, 8), "ollama", "qwen3.5:4b", 16384),
    ("Colab: TPU v5e-1", [], host("colab", 47, 24), "ollama", "qwen3.5:4b", 16384),
    ("Colab: TPU v6e-1", [], host("colab", 176, 44), "ollama", "qwen3.5:35b-a3b", 16384),
    ("Kaggle: CPU", [], host("kaggle", 31, 4), "ollama", "qwen3.5:4b", 16384),
    ("Kaggle: TPU v5e-8", [], host("kaggle", 377, 224), "ollama", "qwen3.5:35b-a3b", 16384),
]


def main():
    for name, gpus, h, engine, model, ctx in COMBOS:
        pre = catalog.presets(gpus, h)
        assert pre, f"{name}: no preset"
        d = pre[0]
        assert d["engine"] == engine, f"{name}: engine {d['engine']} != {engine}"
        assert d["servers"][0]["hf"] == model, f"{name}: default {d['servers'][0]['hf']} != {model}"
        assert d["fits"] == "yes", f"{name}: default only {d['fits']}"
        for p in pre:
            assert p["fits"] in ("yes", "tight"), f"{name}: {p['id']} listed but {p['fits']}"
            for s in p["servers"]:
                assert s["ctx"] >= 8192, f"{name}: {p['id']} {s['role']} context {s['ctx']}"
                assert s.get("engine") == p["engine"], f"{name}: {p['id']} mixes engines"
                assert set(s["gpus"]) <= {g["index"] for g in gpus}, f"{name}: {p['id']} uses a GPU it lacks"
        assert d["servers"][0]["ctx"] >= ctx, f"{name}: default context {d['servers'][0]['ctx']} < {ctx}"
        ids = [p["id"] for p in pre]
        assert len(ids) == len(set(ids)), f"{name}: duplicate preset ids {ids}"
        print(f"PASS  {name:<22} {engine:<6} {model} ({len(pre)} layouts)")

    # Forced Ollama on a vLLM GPU, and the 14B KV maths: a T4 holds 8k context, never a 32k vLLM refuses.
    os.environ["SABHA_ENGINE"] = "ollama"
    assert all(p["engine"] == "ollama" for p in catalog.presets(gp(T4), host("colab", 12.7, 2)))
    del os.environ["SABHA_ENGINE"]
    arch = next(p for p in catalog.presets(gp(T4), host("colab", 12.7, 2)) if p["id"] == "architect-14b")
    assert arch["servers"][0]["ctx"] == 8192, arch["servers"][0]["ctx"]
    print("PASS  forced Ollama engine; 14B on one T4 gets the 8k context that fits")

    # The shim in front of Ollama: vLLM's thinking switch becomes Ollama's, an explicit effort wins.
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
    from ollama_dialect import translate
    assert translate({"chat_template_kwargs": {"enable_thinking": False}}) == {"reasoning_effort": "none"}
    assert translate({"chat_template_kwargs": {"enable_thinking": True}}) == {"reasoning_effort": "medium"}
    assert translate({"reasoning_effort": "high", "chat_template_kwargs": {"enable_thinking": False}}) == {"reasoning_effort": "high"}
    assert translate({"messages": []}) == {"messages": []}
    assert translate({"think": False})["reasoning_effort"] == "none"
    print("PASS  Ollama shim maps enable_thinking to reasoning_effort")
    print("ALL PRESET TESTS PASSED")


if __name__ == "__main__":
    main()
