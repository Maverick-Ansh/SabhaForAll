"""Capture successive real, CPU-only Chrome test observations for the L4 replay."""

import json
import runpy
import tempfile
from pathlib import Path


def capture():
    harness = runpy.run_path("tests/test_skydive_browser.py")["_Harness"]
    dest = Path("bench/box")
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        h = harness(Path(directory))
        try:
            h.start()
            complex_obs = h.run(h.reset_main())
            assert complex_obs["title"] == "Skydive Test Main"
            assert all(
                not e.get("value") or set(e["value"]) <= {"•", "*"}
                for e in complex_obs["elements"]
                if e.get("type") == "password"
            )
            (dest / "complex.json").write_text(json.dumps(complex_obs), encoding="utf-8")
            h.run(h.browser.act({"kind": "navigate", "url": h.base_url + "/e2e.html"}))
            for i in range(9):
                obs = h.run(h.browser.observe())
                assert obs["title"] == "Skydive E2E Shop" and obs["shot"]["b64"]
                assert obs["elements"][0]["name"] == f"Count up ({i})"
                assert obs["elements"][1]["role"] == "textbox"
                (dest / f"form-{i}.json").write_text(json.dumps(obs), encoding="utf-8")
                if i < 8:
                    result = h.run(h.browser.act({"kind": "click", "id": 1}))
                    assert result["status"] == "done", result
        finally:
            h.close()


if __name__ == "__main__":
    capture()
