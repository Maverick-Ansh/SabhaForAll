"""End-to-end tests for Multi-Colab T4 Pooling (1x -> 2x -> 3x -> 4x accounts),
Fleet-Aware Nirmana compute inventory & atomic multi-box preset apply,
and Ira's autonomous model, worker-cell, and custom Agent Config spin-up.

Run: python tests/test_multi_colab.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from aiohttp import ClientSession, web

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["SABHA_BOX_POLL_S"] = "2"
os.environ["SABHA_BOXES_LOCAL"] = "1"

from sabha import box as box_mod  # noqa: E402
from sabha import catalog  # noqa: E402
from sabha.server import Config, Hub, create_app  # noqa: E402


async def start_site(app: web.Application) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port


def write_t4_boot(data_dir: Path, label: str = "Tesla T4") -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "boot.json").write_text(
        json.dumps({
            "stage": "ready",
            "ready": True,
            "gpus": [{"index": 0, "name": label, "mem_mb": 15360}],
            "steps": [],
        }),
        encoding="utf-8",
    )


def read_layout(data_dir: Path) -> list[dict]:
    p = data_dir / "run" / "layout.json"
    if not p.exists():
        return []
    return json.loads(p.read_text("utf-8")).get("servers") or []


def test_worker_role_and_model_env() -> None:
    """Verify SABHA_ROLE and SABHA_MODEL overrides on single-T4 workers."""
    old = {k: os.environ.get(k) for k in ("SABHA_ROLE", "SABHA_MODEL", "SABHA_PRESET")}
    try:
        os.environ.pop("SABHA_MODEL", None)
        os.environ["SABHA_ROLE"] = "reader"
        srvs = box_mod.default_servers([{"index": 0, "name": "Tesla T4", "mem_mb": 15360}])
        assert len(srvs) == 1 and srvs[0]["role"] == "reader" and srvs[0]["port"] == 8002, srvs

        os.environ["SABHA_MODEL"] = "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ"
        os.environ["SABHA_ROLE"] = "m3"
        srvs2 = box_mod.default_servers([{"index": 0, "name": "Tesla T4", "mem_mb": 15360}])
        assert len(srvs2) == 1 and srvs2[0]["role"] == "m3" and srvs2[0]["port"] == 8003, srvs2
        assert srvs2[0]["hf"] == "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ", srvs2
        print("PASS  Worker SABHA_ROLE & SABHA_MODEL single-T4 boot overrides")
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def test_multi_colab_and_ira_e2e() -> None:
    with tempfile.TemporaryDirectory(prefix="sabha_mcolab_") as td:
        base = Path(td)
        runners = []
        hubs = []

        # Create 1 Primary Colab T4 Hub + 3 Slim Colab T4 Worker Boxes (total 4x T4 = 60 GB)
        hub_dir = base / "colab1"
        write_t4_boot(hub_dir)
        hub_cfg = Config(host="127.0.0.1", port=0, data_dir=hub_dir, token="hub-master-secret")
        hub = Hub(hub_cfg)
        hub.platform = "colab"
        # Seed local layout as deep 9B (just like Colab Account #1 on first boot)
        hub.nirmana.set_node_layout({
            "servers": [{"role": "deep", "hf": "cyankiwi/Qwen3.5-9B-AWQ-4bit", "gpus": [0]}],
            "why": "initial Colab T4 #1",
        })
        hub.models.create({
            "name": "Qwen3.5 9B (4-bit) (deep)", "kind": "chat",
            "base_url": "http://127.0.0.1:18999/v1", "served_name": "deep",
        })
        r_hub, port_hub = await start_site(create_app(hub))
        hub.cfg.port = port_hub
        hub.public_link = f"http://127.0.0.1:{port_hub}/#token={hub_cfg.token}"
        runners.append(r_hub)
        hubs.append(hub)

        worker_dirs: list[Path] = []
        worker_hubs: list[Hub] = []
        for idx in (2, 3, 4):
            wdir = base / f"colab{idx}"
            write_t4_boot(wdir)
            wcfg = Config(host="127.0.0.1", port=0, data_dir=wdir, token=f"worker-tok-{idx}", worker=True)
            wh = Hub(wcfg)
            wh.platform = "colab"
            rw, pw = await start_site(create_app(wh))
            wh.cfg.port = pw
            wh.public_link = f"http://127.0.0.1:{pw}/#token={wcfg.token}"
            runners.append(rw)
            worker_dirs.append(wdir)
            worker_hubs.append(wh)

        try:
            async with ClientSession() as http:
                hdr = {"Authorization": f"Bearer {hub_cfg.token}"}

                # 1. 1x Colab T4 baseline: fleet summary + smart invite for Account #2 (auto-role = reader!)
                async with http.get(f"http://127.0.0.1:{port_hub}/api/nirmana/fleet", headers=hdr) as r:
                    assert r.status == 200
                    f1 = await r.json()
                assert f1["total_gpus"] == 1 and f1["total_vram_gb"] == 15 and f1["boxes_up"] == 1, f1
                assert "1× T4" in f1["headline"] or "1×" in f1["headline"], f1
                assert any(p["id"] == "fleet-single-9b" for p in f1["presets"]), f1["presets"]

                async with http.get(
                    f"http://127.0.0.1:{port_hub}/api/boxes/invite?origin=http://127.0.0.1:{port_hub}&kind=colab",
                    headers=hdr,
                ) as r:
                    assert r.status == 200
                    inv2 = await r.json()
                assert inv2["next_label"] == "Colab-T4-2" and inv2["next_role"] == "reader", inv2
                assert hub_cfg.token not in inv2["one_liner"], "master token leaked!"
                assert 'SABHA_COLAB_SECRETS="0"' in inv2["one_liner"], inv2["one_liner"]
                assert "sabha_colab_worker.ipynb" in inv2["colab_url"], inv2["colab_url"]
                jt = inv2["join_token"]
                jhdr = {"Authorization": f"Bearer {jt}"}
                print("PASS  1x Colab T4 inventory + scoped Colab-T4-2 invite (auto-role=reader, silent boot)")

                # 2. Pool Account #2 -> 2x T4 (30 GB) unlocks Dual 9B, Dual 14B, Research Duo, 4x Swarm!
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/boxes/announce",
                    headers=jhdr,
                    json={"link": worker_hubs[0].public_link, "label": "Colab-T4-2"},
                ) as r:
                    assert r.status == 200, await r.text()
                    b2 = await r.json()
                async with http.get(f"http://127.0.0.1:{port_hub}/api/nirmana/fleet", headers=hdr) as r:
                    f2 = await r.json()
                assert f2["total_gpus"] == 2 and f2["total_vram_gb"] == 30 and f2["boxes_up"] == 2, f2
                p2_ids = {p["id"] for p in f2["presets"]}
                assert {"fleet-dual-9b", "fleet-dual-14b", "fleet-research-duo", "fleet-small-swarm"} <= p2_ids, p2_ids
                print(f"PASS  2x Colab T4 pooled -> {f2['headline']} ({len(p2_ids)} fleet presets unlocked)")

                # 3. Pool Account #3 -> 3x T4 (45 GB) unlocks Triple 9B, Tri-Specialist, Research Turbo, 6x Swarm!
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/boxes/announce",
                    headers=jhdr,
                    json={"link": worker_hubs[1].public_link, "label": "Colab-T4-3"},
                ) as r:
                    assert r.status == 200
                async with http.get(f"http://127.0.0.1:{port_hub}/api/nirmana/fleet", headers=hdr) as r:
                    f3 = await r.json()
                assert f3["total_gpus"] == 3 and f3["total_vram_gb"] == 45 and f3["boxes_up"] == 3, f3
                p3_ids = {p["id"] for p in f3["presets"]}
                assert {"fleet-triple-9b", "fleet-tri-specialist", "fleet-research-turbo", "fleet-small-swarm"} <= p3_ids, p3_ids
                print(f"PASS  3x Colab T4 pooled -> {f3['headline']} ({len(p3_ids)} fleet presets unlocked)")

                # 4. Pool Account #4 -> 4x T4 (60 GB) unlocks 4x 9B Fleet, Full Specialist Council, 4x 14B, 8x Swarm!
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/boxes/announce",
                    headers=jhdr,
                    json={"link": worker_hubs[2].public_link, "label": "Colab-T4-4"},
                ) as r:
                    assert r.status == 200
                async with http.get(f"http://127.0.0.1:{port_hub}/api/nirmana/fleet", headers=hdr) as r:
                    f4 = await r.json()
                assert f4["total_gpus"] == 4 and f4["total_vram_gb"] == 60 and f4["boxes_up"] == 4, f4
                p4_ids = {p["id"] for p in f4["presets"]}
                assert {"fleet-scale-9b", "fleet-specialist-council", "fleet-heavy-14b", "fleet-small-swarm"} <= p4_ids, p4_ids
                print(f"PASS  4x Colab T4 pooled -> {f4['headline']} ({len(p4_ids)} fleet presets unlocked)")

                # 5. Atomic 1-Click Fleet Apply across ALL 4 Colab accounts ("Full Specialist Council")!
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/nirmana/fleet/apply",
                    headers=hdr,
                    json={"preset_id": "fleet-specialist-council"},
                ) as r:
                    assert r.status == 200, await r.text()
                    app_res = await r.json()
                assert app_res["ok"] and app_res["boxes_updated"] == 4 and not app_res["errors"], app_res
                assert read_layout(hub_dir)[0]["hf"] == "Qwen/Qwen3-14B-AWQ"
                assert read_layout(worker_dirs[0])[0]["hf"] == "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ"
                assert read_layout(worker_dirs[0])[0]["role"] == "reader"
                assert read_layout(worker_dirs[1])[0]["hf"] == "cyankiwi/Qwen3.5-9B-AWQ-4bit"
                assert read_layout(worker_dirs[2])[0]["hf"] == "Qwen/Qwen3.5-4B"
                print("PASS  Atomic 4-box Fleet Preset Apply dispatched 14B + Coder14B + 9B + 4B across all 4 Colab boxes")

                # 6. Atomic 8x Mega Swarm apply (2x 2B packed on EVERY single Colab T4!)
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/nirmana/fleet/apply",
                    headers=hdr,
                    json={"preset_id": "fleet-small-swarm"},
                ) as r:
                    assert r.status == 200, await r.text()
                    sw_res = await r.json()
                assert sw_res["boxes_updated"] == 4 and not sw_res["errors"], sw_res
                assert all(len(read_layout(d)) == 2 for d in [hub_dir, *worker_dirs]), "expected 2 packed servers per T4"
                print("PASS  Atomic 8x Small Swarm (2x 2B packed on every Colab T4 = 8 concurrent servers)")

                # 7. Ira Orchestrate API + Worker Cell minting
                async with http.get(f"http://127.0.0.1:{port_hub}/api/ira/orchestrate", headers=hdr) as r:
                    assert r.status == 200
                    orch = await r.json()
                assert orch["fleet"]["total_gpus"] == 4 and len(orch["fleet"]["presets"]) >= 4, orch
                async with http.post(f"http://127.0.0.1:{port_hub}/api/ira/worker-cell", headers=hdr, json={"kind": "colab"}) as r:
                    assert r.status == 200
                    wc = await r.json()
                assert wc["box_number"] == 5 and wc["next_label"] == "Colab-T4-5", wc
                print("PASS  Ira /api/ira/orchestrate & /api/ira/worker-cell (ready to scale to Colab-T4-5!)")

                # 8. Ira Autonomous Spin-Up: Test 3 distinct Agent Configs + Fan Favourites + MakeYourWorkFlow!
                # 8a. Custom CUDA & Systems Squad
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/ira/spinup",
                    headers=hdr,
                    json={
                        "goal": "Spin up a CUDA kernel architect, performance profiler critic, and benchmark engineer for PyTorch",
                        "save_favorites": True,
                        "create_workflow": True,
                        "apply_recommended_preset": True,
                    },
                ) as r:
                    assert r.status == 201, await r.text()
                    sp1 = await r.json()
                assert sp1["ok"] and len(sp1["agents"]) == 3, sp1
                assert sp1["workflow"] and len(sp1["workflow"]["nodes"]) == 3, sp1["workflow"]
                assert sp1["preset_applied"] and sp1["preset_applied"]["boxes_updated"] == 4, sp1["preset_applied"]
                assert len(sp1["favorites_saved"]) == 3, sp1["favorites_saved"]
                crew_names = {a["name"] for a in hub.store.agents.values()}
                assert {"Kael", "Nisha", "Rohan"} <= crew_names, crew_names
                print("PASS  Ira spun up 3 custom CUDA/Systems agent configs + Fan Favourites + Workflow + applied 4-box preset")

                # 8b. Curated Royal Agent recruitment via Ira
                async with http.post(
                    f"http://127.0.0.1:{port_hub}/api/ira/spinup",
                    headers=hdr,
                    json={"goal": "Recruit Vikram and Mira into my crew"},
                ) as r:
                    assert r.status == 201, await r.text()
                    sp2 = await r.json()
                assert {a["name"] for a in sp2["agents"]} == {"Vikram", "Mira"}, sp2["agents"]
                print("PASS  Ira recruited curated Royal Agents (Vikram & Mira) cleanly")

                # 8c. Direct Ira Chat executes compute checks, worker cells, preset switches, and Security Red-Team spin-up!
                async with http.post(f"http://127.0.0.1:{port_hub}/api/ira/chat", headers=hdr,
                                     json={"text": "How many GPUs do I have right now?"}) as r:
                    ch1 = await r.json()
                assert ch1["action"]["kind"] == "compute_status" and "60 GB" in ch1["message"]["text"], ch1

                async with http.post(f"http://127.0.0.1:{port_hub}/api/ira/chat", headers=hdr,
                                     json={"text": "Give me a Colab worker cell for my next account"}) as r:
                    ch2 = await r.json()
                assert ch2["action"]["kind"] == "worker_cell" and "Colab-T4-5" in ch2["message"]["text"], ch2

                async with http.post(f"http://127.0.0.1:{port_hub}/api/ira/chat", headers=hdr,
                                     json={"text": "Spin up a security red-team agent squad to audit our API"}) as r:
                    ch3 = await r.json()
                assert ch3["action"]["kind"] == "agent_config" and len(ch3["action"]["spinup"]["agents"]) == 3, ch3
                assert {"Vex", "Asha", "Samar"} <= {a["name"] for a in hub.store.agents.values()}
                print("PASS  Ira direct chat executed compute status, worker cell minting & Security Red-Team spin-up")

                # 8d. Brain-Dump parses & runs agent_config + compute tasks end-to-end
                async with http.post(f"http://127.0.0.1:{port_hub}/api/ira/dump", headers=hdr, json={
                    "text": "Spin up an ML research ablation squad; check my GPUs and recommend a preset",
                    "source": "voice",
                }) as r:
                    assert r.status == 201
                    dmp = await r.json()
                kinds = {t["kind"] for t in dmp["tasks"]}
                assert {"agent_config", "compute"} <= kinds, kinds
                await asyncio.sleep(0.8)
                async with http.get(f"http://127.0.0.1:{port_hub}/api/ira", headers=hdr) as r:
                    st_after = await r.json()
                done_kinds = {t["kind"] for t in st_after["tasks"] if t["status"] == "done"}
                assert {"agent_config", "compute"} <= done_kinds, st_after["tasks"]
                print("PASS  Ira Brain-Dump decomposed & executed agent_config + compute tasks live")
        finally:
            for r in runners:
                await r.cleanup()


def main() -> int:
    test_worker_role_and_model_env()
    asyncio.run(test_multi_colab_and_ira_e2e())
    print("ALL MULTI-COLAB & IRA SPIN-UP TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
