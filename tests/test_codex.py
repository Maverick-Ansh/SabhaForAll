"""Tests for Sabha Code Codex (extractor, 2-agent multi-pass engine, HTML exporter, 2x T4 presets)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sabha import catalog
from sabha.codex_extract import extract_file, extract_text
from sabha.server import Config, Hub, create_app


def test_presets_2x_t4() -> None:
    gpus = [{"index": 0, "name": "Tesla T4", "mem_mb": 15360}, {"index": 1, "name": "Tesla T4", "mem_mb": 15360}]
    pre = catalog.presets(gpus)
    assert len(pre) >= 4, pre
    assert "Dual 9B" in pre[0]["title"], pre[0]
    assert len(pre[0]["servers"]) == 2
    assert pre[0]["servers"][0]["hf"] == "cyankiwi/Qwen3.5-9B-AWQ-4bit"
    assert pre[0]["servers"][1]["hf"] == "cyankiwi/Qwen3.5-9B-AWQ-4bit"
    assert pre[0]["servers"][0]["gpus"] == [0]
    assert pre[0]["servers"][1]["gpus"] == [1]
    assert "27B" in pre[1]["title"], pre[1]
    assert pre[1]["servers"][0]["hf"] == "cyankiwi/Qwen3.5-27B-AWQ-4bit"
    assert pre[1]["servers"][0]["tp"] == 2
    assert "14B" in pre[2]["title"], pre[2]
    assert len(pre[2]["servers"]) == 2
    print("PASS  2x T4 presets (Dual 9B default + Strong 27B + Dual 14B + Balanced)")


def test_extract_notebook_and_text() -> None:
    nb_doc = extract_file(ROOT / "kaggle" / "sabha_kaggle.ipynb")
    assert nb_doc["stats"]["code_cells"] == 2, nb_doc["stats"]
    assert nb_doc["stats"]["markdown_cells"] >= 1, nb_doc["stats"]
    assert nb_doc["stats"]["code_lines"] > 20
    print("PASS  Kaggle notebook extraction (markdown + 2 code cells)")

    sample = """Cell [00] | id: abc123 | type: code
import torch
x = torch.randn(4, 8)
print(x.shape)
Output:
torch.Size([4, 8])
Cell [01] | id: def456 | type: code
def norm(t):
    return t / (t.norm(dim=-1, keepdim=True) + 1e-6)
y = norm(x)
print(y.mean().item())
Output:
0.0123
"""
    txt_doc = extract_text(sample, title="sample_transcript")
    assert txt_doc["stats"]["cells"] == 2, txt_doc["stats"]
    assert txt_doc["stats"]["cells_with_output"] == 2
    assert "torch.Size([4, 8])" in txt_doc["cells"][0]["output"]
    assert txt_doc["cells"][1]["start_line"] == 4
    print("PASS  Transcript cell + output extraction")


async def test_codex_end_to_end() -> None:
    with tempfile.TemporaryDirectory() as td:
        hub = Hub(Config(data_dir=Path(td), demo=True, no_auth=True))
        app = create_app(hub)
        async with TestClient(TestServer(app)) as cli:
            nb_bytes = (ROOT / "kaggle" / "sabha_kaggle.ipynb").read_bytes()
            r = await cli.post("/api/codex/upload?name=sabha_kaggle.ipynb", data=nb_bytes)
            assert r.status == 201, await r.text()
            up = await r.json()

            r = await cli.post("/api/codex", json={"upload_id": up["upload_id"], "title": "Sabha Launcher"})
            assert r.status == 201, await r.text()
            cid = (await r.json())["id"]

            d = {}
            for _ in range(50):
                await asyncio.sleep(0.15)
                d = await (await cli.get(f"/api/codex/{cid}")).json()
                if d["status"] == "done":
                    break
            assert d["status"] == "done", d
            assert len(d["line_explanations"]) == d["doc"]["stats"]["code_lines"]
            assert len(d["blocks"]) >= 2
            assert len(d["multiblocks"]) >= 1
            assert d["architecture"] and d["architecture"]["headline"]

            r_html = await cli.get(f"/api/codex/{cid}/artifact.html")
            assert r_html.status == 200
            html = await r_html.text()
            assert "Sabha Launcher" in html and "codex-data" in html and "SeeEverything" in html

            r_arch = await cli.get("/api/archive")
            assert r_arch.status == 200
            arch = await r_arch.json()
            assert any(j["id"] == cid for j in arch["codex"])

            r_json = await cli.get(f"/api/codex/{cid}/artifact.json")
            assert r_json.status == 200
            parsed = json.loads(await r_json.text())
            assert parsed["id"] == cid

            r_del = await cli.delete(f"/api/codex/{cid}")
            assert r_del.status == 200
            print("PASS  Codex REST API + 2-agent demo + standalone HTML & JSON artifacts")


async def test_parallel_dual_gpu_and_megascale() -> None:
    """Verify least-loaded dual-GPU dispatch, compact row parsing, and mega-scale auto-tiering."""
    from unittest.mock import patch
    from sabha.codex import _fast_trivial_line, _split_windows

    assert _fast_trivial_line("}") is not None and _fast_trivial_line("else:") is not None
    assert _fast_trivial_line("x = compute_loss(y)") is None

    with tempfile.TemporaryDirectory() as td:
        hub = Hub(Config(data_dir=Path(td), demo=False, no_auth=True))
        try:
            # Register two live chat models (deep + reader) and verify concurrent auto calls balance across BOTH
            hub.store.models.clear()
            hub.store.models["m_deep"] = {"id": "m_deep", "name": "Qwen3.5 9B (deep)", "served_name": "deep", "kind": "chat", "status": "ready", "base_url": "http://127.0.0.1:8001/v1"}
            hub.store.models["m_reader"] = {"id": "m_reader", "name": "Qwen3.5 9B (reader)", "served_name": "reader", "kind": "chat", "status": "ready", "base_url": "http://127.0.0.1:8002/v1"}
            seen_models: list[str] = []

            async def fake_llm(model, system, prompt, max_tokens=2000, **kw):
                seen_models.append(model["id"])
                await asyncio.sleep(0.05)
                if "TARGET LINES" in prompt:
                    import re
                    ns = [int(m) for m in re.findall(r"^L(\d+):", prompt.split("TARGET LINES")[1].split("CONTEXT AFTER")[0], re.M)]
                    return {"lines": [[n, f"Step {n}", f"Explains line {n} cleanly.", "compute"] for n in ns]}
                if "WINDOW TO BRACKET" in prompt:
                    import re
                    m = re.search(r"WINDOW TO BRACKET \(lines L(\d+)\.\.L(\d+)\)", prompt)
                    s, e = int(m.group(1)), int(m.group(2))
                    return {"blocks": [{"start_line": s, "end_line": e, "title": f"Window {s}-{e}", "core_purpose": "Core logic.", "how": "Runs step.", "inputs": [], "outputs": [], "output_evidence": "", "hue": "sky", "sub_blocks": []}]}
                return {"architecture": {"headline": "Test arch", "summary": "Test summary", "layers": []},
                        "multiblocks": [{"id": "MB01", "title": "Core", "core_purpose": "Main", "architecture_role": "Drives all", "block_ids": ["B01"], "key_outcomes": "", "hue": "sky", "relations": []}],
                        "relations": [], "block_roles": {"B01": "Main role"}}

            code = "\n".join(f"def fn_{i}(x):\n    y = x + {i}\n    return y" for i in range(45))
            summary = hub.codex.create({"code": code, "title": "Parallel Dual GPU Test"}, start=False)
            cid = summary["id"]
            with patch.object(hub.codex, "_llm_json", side_effect=fake_llm):
                await hub.codex._run_job(cid)
            art = hub.codex.jobs[cid]
            assert art["status"] == "done", art.get("error")
            assert "m_deep" in seen_models and "m_reader" in seen_models, seen_models
            assert len(art["line_explanations"]) == art["doc"]["stats"]["code_lines"]
            print(f"PASS  Dual-GPU least-loaded parallel balancing ({seen_models.count('m_deep')} deep + {seen_models.count('m_reader')} reader calls)")
        finally:
            hub.store.close()


def main() -> None:
    test_presets_2x_t4()
    test_extract_notebook_and_text()
    asyncio.run(test_codex_end_to_end())
    asyncio.run(test_parallel_dual_gpu_and_megascale())
    print("ALL CODEX TESTS PASSED")


if __name__ == "__main__":
    main()
