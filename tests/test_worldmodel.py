"""Tests for Sabha World Model (ADITI Core v1.0 / Shrishti) core, data verifier, and HTTP routes."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sabha.provision import agent_token
from sabha.server import Config, Hub, create_app
from sabha.worldmodel.data import (
    create_sabha_desk_db,
    generate_ast_mutants,
    generate_ood_records,
    generate_sabha_desk_sql_records,
    verify_mbpp_candidate,
    verify_sql_candidate,
)


def test_data_verifiers() -> None:
    # 1. Python sandbox + AST mutator
    code = "def clamp_pos(x):\n    if x < 0:\n        return 0\n    return x\n"
    ok, msg = verify_mbpp_candidate(code, [], ["assert clamp_pos(-3) == 0", "assert clamp_pos(5) == 5"])
    assert ok, f"canonical failed: {msg}"
    mutants = generate_ast_mutants(code, max_mutants=6)
    assert len(mutants) >= 2, f"expected AST mutants, got {mutants}"
    failed_any = any(not verify_mbpp_candidate(m, [], ["assert clamp_pos(-3) == 0", "assert clamp_pos(5) == 5"])[0] for m in mutants)
    assert failed_any, "at least one AST mutant must fail unit tests"

    # 2. Sabha Desk SQL verifier (if duckdb installed)
    try:
        import duckdb  # noqa: F401
        has_duckdb = True
    except ImportError:
        has_duckdb = False
    if has_duckdb:
        con = create_sabha_desk_db()
        ok_w, msg_w = verify_sql_candidate(con, "DROP TABLE orders; SELECT 1", "SELECT 1")
        assert not ok_w and "PolicyViolation" in msg_w, f"write guard failed: {msg_w}"
        con.close()
        sql_recs = generate_sabha_desk_sql_records(model=None, tokenizer=None, k_llm=0)
        splits = {r["split"] for r in sql_recs}
        assert {"train", "val", "test"} <= splits, f"missing splits: {splits}"
        assert sum(r["label"] == 1 for r in sql_recs) >= 25
        assert sum(r["label"] == 0 for r in sql_recs) >= 60

    # 3. Zero-shot OOD suite
    ood = generate_ood_records()
    assert len(ood) == 40 and all(r["split"] == "ood" and r["label"] == -1 for r in ood)
    print("OK: data verifiers (AST mutator, DuckDB SQL verifier, 40 OOD traps)")


def test_torch_core_and_engine() -> None:
    try:
        import torch
    except ImportError:
        print("SKIP: torch not installed locally; core tensor test will run on GPU box")
        return

    from sabha.worldmodel.core import (
        ADITICoreV1,
        ADITIEnsembleV1,
        FourQuadrantEnergyLossV1,
        QuadrantConfigV1,
    )
    from sabha.worldmodel.engine import ADITIEngine

    torch.manual_seed(7)
    N, bands, d = 32, 3, 64
    q_v = torch.randn(N, bands, d) * 0.5
    a_v = torch.randn(N, bands, d) * 0.5
    g_v = torch.randn(N, bands, d) * 0.5
    zn_v = torch.randn(N, bands, d) * 0.5

    q_t = torch.randn(N, bands, d) * 0.5 + 0.3
    a_t = torch.randn(N, bands, d) * 0.5 - 0.8
    g_t = torch.randn(N, bands, d) * 0.5 + 0.3
    zn_t = torch.randn(N, bands, d) * 0.5 + 0.9

    m1 = ADITICoreV1(d_llm=d, n_bands=bands, d_z=32, simnorm_dim=8, n_heads=2)
    m2 = ADITICoreV1(d_llm=d, n_bands=bands, d_z=32, simnorm_dim=8, n_heads=2)
    m1.manifold_barrier.fit_id_manifold(q_v, a_v, g_v)
    m2.manifold_barrier.fit_id_manifold(q_v, a_v, g_v)

    crit = FourQuadrantEnergyLossV1(QuadrantConfigV1())
    loss, stats = crit(m1, q_v, a_v, g_v, zn_v, q_t, a_t, g_t, zn_t)
    assert torch.isfinite(loss) and loss.item() > 0, f"bad loss: {stats}"
    loss.backward()

    ens = ADITIEnsembleV1([m1, m2], beta_epist=0.75)
    e_id, _, aux_id = ens(q_v[:4], a_v[:4], g_v[:4])
    e_ood, _, aux_ood = ens(q_v[:4] * 12.0 + 9.0, a_v[:4] * 12.0 - 9.0, g_v[:4] * 12.0)
    assert e_ood.mean().item() > e_id.mean().item(), "OOD manifold barrier must raise OOD energy"

    with tempfile.TemporaryDirectory() as td:
        p = str(Path(td) / "bundle.pt")
        eng = ADITIEngine(
            ensemble=ens, tau_low=-0.5, tau_safe=0.5, tau_high=2.5,
            host_model_name="mock-host", bands=[[1], [2], [3]], d_llm=d, n_bands=bands,
            device="cpu", anchor_cache={"q": q_v[:8], "a": a_v[:8], "g": g_v[:8]},
            benchmark_card={"test": True},
        )
        eng.save(p)
        eng2 = ADITIEngine.load(p, device="cpu")
        assert eng2.tau_high == 2.5 and eng2.benchmark_card == {"test": True}
    print("OK: torch ADITICoreV1 / ADITIEnsembleV1 / FourQuadrantEnergyLossV1 / save+load")


async def _run_http_tests() -> None:
    with tempfile.TemporaryDirectory() as td:
        # Mock OpenAI server behind FleetRouter so /api/worldmodel/workflow can run end-to-end
        call_n = {"n": 0}

        async def mock_chat(request: web.Request) -> web.Response:
            call_n["n"] += 1
            n = call_n["n"]
            body = await request.json()
            code = f"```python\ndef solve(x):\n    return x + {n}\n```"
            return web.json_response({
                "id": f"cmpl-{n}",
                "object": "chat.completion",
                "model": body.get("model", "deep"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": code}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
            })

        mock_app = web.Application()
        mock_app.router.add_post("/v1/chat/completions", mock_chat)
        mock_runner = web.AppRunner(mock_app)
        await mock_runner.setup()
        mock_site = web.TCPSite(mock_runner, "127.0.0.1", 0)
        await mock_site.start()
        mock_port = mock_site._server.sockets[0].getsockname()[1]

        tok = "master-wm-token"
        ag_tok = agent_token(tok)
        hub = Hub(Config(host="127.0.0.1", port=0, data_dir=Path(td), token=tok, coordinator=True))
        app = create_app(hub)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        hub.cfg.port = port

        # Register mock ready deep model for FleetRouter
        hub.store.models["m_deep"] = {
            "id": "m_deep", "name": "Mock Deep", "kind": "chat",
            "base_url": f"http://127.0.0.1:{mock_port}/v1",
            "served_name": "deep", "status": "ready", "concurrency": 4, "context_window": 32768,
        }

        base = f"http://127.0.0.1:{port}"
        hdr_master = {"Authorization": f"Bearer {tok}"}
        hdr_agent = {"Authorization": f"Bearer {ag_tok}"}

        class _FakeDecision:
            def __init__(self, cands, labels):
                self.cands = cands
                self.labels = labels or [f"c{i}" for i in range(len(cands))]

            def to_dict(self):
                return {
                    "selected_idx": 0,
                    "routing_zone": "FAST_GEODESIC",
                    "allowed_horizon": 12,
                    "min_energy": -1.8,
                    "epistemic_std": 0.12,
                    "tau_low": -0.5,
                    "tau_safe": 0.5,
                    "tau_high": 2.5,
                    "latency_ms": 11.4,
                    "candidates": [
                        {"index": i, "label": self.labels[i], "E_prod": -1.8 + i * 1.5,
                         "E_mean": -1.9 + i * 1.5, "E_epistemic_std": 0.12,
                         "E_compat": 0.2, "E_goal": 0.1, "E_manifold": 0.05,
                         "llm_softmax_nll": 0.4, "zone": "FAST_GEODESIC" if i == 0 else "SYSTEM2_DELIBERATE"}
                        for i in range(len(self.cands))
                    ],
                }

        class _FakeEngine:
            host_model_name = "mock-host"
            bands = [[10, 11, 12], [16, 17, 18], [21, 22, 23]]
            tau_low, tau_safe, tau_high = -0.5, 0.5, 2.5
            sculpt_events = 0
            benchmark_card = {"he_bon6": 0.75}

            def deliberate(self, goal, state, candidates, labels=None):
                return _FakeDecision(candidates, labels)

            def online_sculpt_blindspot(self, goal, state, valid_action, bad_action, steps=18, lr=8e-4):
                self.sculpt_events += 1
                return {"E_valid_before": 0.8, "E_valid_after": -1.9, "E_bad_before": -0.3,
                        "E_bad_after": 4.7, "anchor_mean_drift": 0.03, "sculpt_events": self.sculpt_events}

        async with aiohttp.ClientSession() as sess:
            # 1. Unauthenticated -> 401
            async with sess.get(f"{base}/api/worldmodel") as r:
                assert r.status == 401

            # 2. Status works with agent_token too
            async with sess.get(f"{base}/api/worldmodel", headers=hdr_agent) as r:
                assert r.status == 200
                st = await r.json()
                assert st["loaded"] is False

            # 3. Deliberate before load -> 409
            async with sess.post(f"{base}/api/worldmodel/deliberate", headers=hdr_agent,
                                 json={"goal": "x", "candidates": ["a"]}) as r:
                assert r.status == 409

            # 4. Agent token CANNOT call load/unload/sculpt (401)
            for ep in ("/api/worldmodel/load", "/api/worldmodel/unload", "/api/worldmodel/sculpt"):
                async with sess.post(f"{base}{ep}", headers=hdr_agent, json={}) as r:
                    assert r.status == 401, f"agent token must be blocked from {ep}, got {r.status}"

            # 4b. Path traversal on /api/worldmodel/load is rejected with 403
            async with sess.post(f"{base}/api/worldmodel/load", headers=hdr_master, json={"path": "/etc/passwd"}) as r:
                assert r.status == 403, f"expected 403 for path traversal, got {r.status}"

            # 5. Attach fake engine & verify deliberate + workflow + sculpt + history
            hub.worldmodel.engine = _FakeEngine()
            hub.worldmodel.device = "cpu"
            hub.worldmodel.bundle_path = "mock.pt"

            async with sess.post(f"{base}/api/worldmodel/deliberate", headers=hdr_agent,
                                 json={"goal": "add 1", "state": "stub", "candidates": ["return x+1", "return x-1"]}) as r:
                assert r.status == 200
                d = await r.json()
                assert d["routing_zone"] == "FAST_GEODESIC" and d["selected_idx"] == 0

            async with sess.post(f"{base}/api/worldmodel/workflow", headers=hdr_agent,
                                 json={"goal": "add 1", "state": "stub", "k": 3, "role": "deep", "task_type": "code"}) as r:
                assert r.status == 200
                wf = await r.json()
                assert wf["k"] == 3 and len(wf["candidates_text"]) == 3
                assert wf["routing_zone"] == "FAST_GEODESIC" and "def solve(x):" in wf["selected_text"]
                assert call_n["n"] == 3

            async with sess.post(f"{base}/api/worldmodel/sculpt", headers=hdr_master,
                                 json={"goal": "add 1", "valid_action": "x+1", "bad_action": "x-1"}) as r:
                assert r.status == 200
                sc = await r.json()
                assert sc["E_valid_after"] < sc["E_bad_after"] and sc["sculpt_events"] == 1

            async with sess.get(f"{base}/api/worldmodel", headers=hdr_master) as r:
                assert r.status == 200
                st2 = await r.json()
                assert st2["loaded"] is True and st2["sculpt_events"] == 1 and len(st2["recent"]) >= 3

        await runner.cleanup()
        await mock_runner.cleanup()
    print("OK: HTTP /api/worldmodel/* routes, auth scoping, workflow & sculpt")


if __name__ == "__main__":
    test_data_verifiers()
    test_torch_core_and_engine()
    asyncio.run(_run_http_tests())
    print("ALL WORLDMODEL TESTS PASSED")
