"""End-to-end tests for holistic Study (Council) document ingestion, figure extraction,
original PDF serving, auth-protected export/asset links, gzip/ETag/security headers,
and concurrent atomic writes.

Run: python tests/test_study_holistic.py
"""
from __future__ import annotations

import base64
import concurrent.futures
import gzip
import io
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sabha import study_docs  # noqa: E402
from sabha.util import atomic_write_json  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def make_png(w: int = 160, h: int = 120) -> bytes:
    """Create a valid RGB PNG image without needing external assets."""
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend((40 + (x % 180), 90 + (y % 120), 210))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")


def make_minimal_pdf() -> bytes:
    """Create a real valid 2-page PDF with readable text paragraphs and section headings."""
    body1 = (
        "BT /F1 18 Tf 50 760 Td (Holistic Research Paper on Sparse Attention) Tj ET\n"
        "BT /F1 13 Tf 50 720 Td (1 Introduction) Tj ET\n"
        "BT /F1 10 Tf 50 695 Td (Large language models spend quadratic time on long sequences. "
        "We introduce HolisticAttn, a clean sparse mechanism that cuts compute by 4.2x while reaching 91.8% accuracy.) Tj ET\n"
        "BT /F1 13 Tf 50 650 Td (2 Method) Tj ET\n"
        "BT /F1 10 Tf 50 625 Td (Each token block computes a lightweight routing score over 16 buckets. "
        "Only the top 25% buckets enter dense self-attention layers, preserving exact recall on long reasoning chains.) Tj ET\n"
    ).encode("latin-1")
    body2 = (
        "BT /F1 13 Tf 50 740 Td (3 Results) Tj ET\n"
        "BT /F1 10 Tf 50 715 Td (On LongBench and Needle-in-a-Haystack, HolisticAttn reaches 91.8% accuracy "
        "compared with 88.4% for the dense baseline, running 3.7x faster on an NVIDIA L4 GPU.) Tj ET\n"
    ).encode("latin-1")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >> endobj\n",
        b"4 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >> endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"6 0 obj << /Length {len(body1)} >> stream\n".encode() + body1 + b"endstream endobj\n",
        f"7 0 obj << /Length {len(body2)} >> stream\n".encode() + body2 + b"endstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for o in objs:
        offs.append(len(out))
        out.extend(o)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offs:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return bytes(out)


def make_docx_with_figure(png: bytes) -> bytes:
    """Create a real .docx ZIP with a heading, paragraphs, a table, and an embedded PNG figure."""
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
            xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr><w:r><w:t>Adaptive Memory Networks</w:t></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>1 Overview</w:t></w:r></w:p>
    <w:p><w:r><w:t>Adaptive Memory Networks compress long context histories into compact latent slots, cutting memory use by 68.5% while preserving reasoning fidelity.</w:t></w:r></w:p>
    <w:p><w:r><w:drawing><a:blip r:embed="rId1"/></w:drawing></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>2 Benchmarks</w:t></w:r></w:p>
    <w:p><w:r><w:t>Across five long-context benchmarks, our model achieves 84.2% average accuracy compared with 79.6% for standard KV caching.</w:t></w:r></w:p>
  </w:body>
</w:document>"""
    rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/figure1.png"/>
</Relationships>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", doc_xml)
        z.writestr("word/_rels/document.xml.rels", rels_xml)
        z.writestr("word/media/figure1.png", png)
    return buf.getvalue()


def multipart_body(filename: str, data: bytes, fields: dict[str, str] | None = None) -> tuple[bytes, str]:
    boundary = "----SabhaTestBoundary987654"
    parts: list[bytes] = []
    for k, v in (fields or {}).items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8") + data + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def unit_tests() -> None:
    # 1) Concurrent atomic_write_json stress test
    tmp = Path(tempfile.mkdtemp(prefix="sabha-atomic-"))
    target = tmp / "state.json"

    def writer(i: int) -> None:
        atomic_write_json(target, {"n": i, "payload": "x" * 2048})

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(writer, i) for i in range(48)]
        for f in futs:
            f.result()
    parsed = json.loads(target.read_text("utf-8"))
    check("atomic_write_json: 48 concurrent writes leave valid JSON", isinstance(parsed.get("n"), int))
    leftovers = list(tmp.glob("*.tmp"))
    check("atomic_write_json: zero leftover temp files", not leftovers, str(leftovers))

    # 2) HTML figure + math extraction (including div.ltx_figure and data-URI PNG)
    png = make_png()
    b64 = base64.b64encode(png).decode("ascii")
    html_doc = f"""<html><head><title>Transformer Test</title></head><body>
    <h2>1 Introduction</h2>
    <p>Self-attention relates positions using <math alttext="\\text{{softmax}}(QK^T/\\sqrt{{d_k}})V">x</math> across every layer cleanly.</p>
    <div class="ltx_figure"><img src="data:image/png;base64,{b64}" width="320" height="200"><span class="ltx_caption">Figure 1: Scaled dot-product architecture.</span></div>
    <h2>2 Results</h2>
    <p>The model reaches 28.4 BLEU on WMT14 English-to-German translation using 3.5 days of training.</p>
    </body></html>"""
    assets = tmp / "html_assets"
    res = study_docs.extract_html(html_doc, assets_dir=assets)
    figs = [p for p in res["paras"] if p["kind"] == "fig"]
    check("html extract: captures ltx_figure with caption & saved asset",
          len(figs) == 1 and "Scaled dot-product" in figs[0]["caption"] and (assets / figs[0]["img"]).is_file(),
          str(figs))
    check("html extract: preserves math LaTeX alttext",
          any("softmax" in p["text"] for p in res["paras"] if p["kind"] == "p"))

    # 3) LaTeX extraction
    tex = r"""\title{FlashKV: Sub-linear Attention}
    \begin{document}
    \begin{abstract}We compress KV caches by 8x with negligible perplexity loss.\end{abstract}
    \section{Introduction}
    Attention scales as $O(N^2)$ with sequence length. FlashKV reduces memory to $O(N)$ cleanly.
    \section{Experiments}
    FlashKV achieves 99.1\% recall at 128k context length while running 3.1x faster on a single GPU.
    \end{document}"""
    lres = study_docs.extract_latex(tex)
    check("latex extract: parses title, abstract & sections",
          "FlashKV" in lres["title"] and "compress KV" in lres["abstract"] and len(lres["sections"]) >= 2,
          str(lres.get("title")))

    # 4) OT1 PDF ligatures + inline math span reconstruction
    cleaned = study_docs._clean_text("zero quantization \x1door and video di\x1busion with di\x1berential e\x1ecient")
    check("ot1 ligatures: restores floor, diffusion, differential, efficient",
          cleaned == "zero quantization floor and video diffusion with differential efficient", repr(cleaned))
    sample_line = {
        "spans": [
            {"font": "F42", "size": 10.9, "origin": (68.0, 676.3), "text": "Suppose observation "},
            {"font": "CMMI10", "size": 10.9, "origin": (180.0, 676.3), "text": "o"},
            {"font": "CMMI8", "size": 8.0, "origin": (186.0, 677.9), "text": "t"},
            {"font": "CMR8", "size": 8.0, "origin": (190.0, 677.9), "text": "+1"},
            {"font": "F42", "size": 10.9, "origin": (205.0, 676.3), "text": " in "},
            {"font": "MSBM10", "size": 10.9, "origin": (220.0, 676.3), "text": "R"},
            {"font": "CMMI8", "size": 8.0, "origin": (228.0, 672.3), "text": "d"},
            {"font": "CMR6", "size": 6.0, "origin": (232.0, 673.7), "text": "LLM"},
        ]
    }
    ltxt, mc, tc, _ = study_docs._reconstruct_line_math(sample_line)
    check("pdf math spans: reconstructs o_{t+1} and \\mathbb{R}^{d_{\\mathrm{LLM}}}",
          "$o_{t+1}$" in ltxt and "\\mathbb{R}^{d_{\\mathrm{LLM}}}" in ltxt, repr(ltxt))

    # 5) Stress-test regression cases: accents, braces, Unicode math, sqrt, adjacent digits, citations, currency, hyphens
    ema_line = {
        "spans": [
            {"font": "Times", "size": 10.0, "origin": (50.0, 100.0), "text": "target encoders ("},
            {"font": "CMR10", "size": 10.0, "origin": (120.0, 100.0), "text": "¯"},
            {"font": "CMMI10", "size": 10.0, "origin": (121.0, 100.0), "text": "θ"},
            {"font": "CMSY10", "size": 10.0, "origin": (128.0, 100.0), "text": "←"},
            {"font": "CMMI10", "size": 10.0, "origin": (140.0, 100.0), "text": "τ"},
            {"font": "CMR10", "size": 10.0, "origin": (146.0, 100.0), "text": "¯"},
            {"font": "CMMI10", "size": 10.0, "origin": (147.0, 100.0), "text": "θ"},
            {"font": "CMR10", "size": 10.0, "origin": (155.0, 100.0), "text": "+(1"},
            {"font": "CMSY10", "size": 10.0, "origin": (170.0, 100.0), "text": "−"},
            {"font": "CMMI10", "size": 10.0, "origin": (176.0, 100.0), "text": "τ"},
            {"font": "CMR10", "size": 10.0, "origin": (182.0, 100.0), "text": ")"},
            {"font": "CMMI10", "size": 10.0, "origin": (186.0, 100.0), "text": "θ"},
            {"font": "Times", "size": 10.0, "origin": (194.0, 100.0), "text": ", as in I-JEPA)"},
        ]
    }
    ema_txt = study_docs._sanitize_para_math(study_docs._reconstruct_line_math(ema_line)[0])
    check("pdf math accents: folds ¯θ into \\bar{\\theta} cleanly",
          r"\bar{\theta}" in ema_txt and "¯" not in ema_txt and ema_txt.count("$") == 2, repr(ema_txt))

    san_cases = [
        ("conv 3$\\times$3 filters", "$3 \\times 3$"),
        ("map ($\\mathcal{E}_{\\theta}(o) \\equiv$0) cleanly", "$\\mathcal{E}_{\\theta}(o) \\equiv 0$"),
        ("cite [RWC$^{+}$19] and [DGV$^{+}$17]", "[RWC+19]"),
        ("noise x$_{0} \\sim \\mathcal{N}($0, I)", "$x_{0} \\sim \\mathcal{N}(0, I)$"),
        ("inv ($\\Delta \\mathbf{A}$)$^{-}$1 done", "$(\\Delta \\mathbf{A})^{-1}$"),
        ("root $√¯\\alpha_{t}$ and $√1 - ¯\\alpha_{t}$", "\\sqrt{\\bar{\\alpha}_{t}}"),
        ("braces $\\{x_{1}, x_{2}$ and $W_{i}}$", r"\}"),
        ("negated $\\tilde{a}_{t}\u0338 = a_{t}$ check", r"\neq"),
        ("cot \\[ L = \\sum_{k=1}^n \\sqrt{a_k} + \\ lambda \\] end", r"\[L = \sum_{k=1}^n \sqrt{a_k} + \lambda\]"),
        ("outer paren $(\\bar{\\theta} \\leftarrow \\theta$, as in I-JEPA)", "($\\bar{\\theta} \\leftarrow \\theta$, as in I-JEPA)"),
        ("double sub $\\bar{\\alpha}_{t}_{-}_{1}$ ok", r"\bar{\alpha}_{t-1}"),
    ]
    for raw_s, expected_sub in san_cases:
        got_s = study_docs._sanitize_para_math(raw_s)
        check(f"sanitize math: {raw_s[:28]}", expected_sub in got_s, repr(got_s))

    mamba_tex = study_docs._tex_escape_math("Δ𝑨𝑁", "Times")
    check("unicode math alnum: converts 𝑨 to \\mathbf{A} and 𝑁 to N",
          r"\mathbf{A}" in mamba_tex and "N" in mamba_tex and "𝑨" not in mamba_tex, repr(mamba_tex))

    dehyph = study_docs._clean_text("second-order co- \nvariance and storage- \nand compute-bound")
    check("clean text: de-hyphenates co-variance while preserving storage- and",
          "covariance" in dehyph and "storage-\nand" in dehyph, repr(dehyph))

    from sabha import study as study_mod
    check("lantern math detection: detects math vs plain prose",
          study_mod._para_has_math("We minimize $\\mathcal{L}(\\theta)$ over batches.")
          and not study_mod._para_has_math("This paper studies world models for robotics."),
          "math detection mismatch")
    bench_row = "Diffusion [53] $\\le 5.40$ PixelCNN [59] 4.60 Sparse [7] 2.80 EBM [11] 6.78 NCSN [55] $8.87\\pm 0.12$ StyleGAN2 [29] $9.74\\pm 0.05$"
    check("lantern math detection: skips benchmark results tables",
          not study_mod._para_has_math(bench_row), "benchmark row wrongly triggered derivation prompt")
    cleaned = study_mod._clean_lantern_math(
        "- $ \\Sigma $: cov, based on $ \\|\\tilde{\\mu} - \\tilde{\\mu}_{\\theta}\\|^{2} $ and `\\Sigma_z`, costs $ 5 and $ 10"
    )
    check("lantern math cleaner: tightens padded $...$ and unwraps backtick TeX without touching currency",
          "$\\Sigma$" in cleaned and "$\\|\\tilde{\\mu} - \\tilde{\\mu}_{\\theta}\\|^{2}$" in cleaned
          and "$\\Sigma_z$" in cleaned and "$ 5 and $ 10" in cleaned, repr(cleaned))
    adj = study_mod._clean_lantern_math("- $x$: shape $(B, L, D)$ - $\\bm{A}$: matrix $(D, N)$")
    check("lantern math cleaner: never merges across adjacent inline $...$ spans",
          "$(B, L, D)$ - $\\bm{A}$" in adj, repr(adj))
    cmex_line = {
        "spans": [
            {"font": "CMEX10", "size": 10.0, "origin": (50.0, 100.0), "text": "X"},
            {"font": "CMMI10", "size": 7.0, "origin": (58.0, 104.0), "text": "t>1"},
            {"font": "CMEX10", "size": 10.0, "origin": (70.0, 100.0), "text": "{z"},
        ]
    }
    cmex_txt = study_docs._reconstruct_line_math(cmex_line)[0]
    check("pdf CMEX10: maps X to \\sum and drops underbrace noise",
          "\\sum" in cmex_txt and "{z" not in cmex_txt, repr(cmex_txt))
    check("lantern prompts: include researcher derivation path section",
          "How a researcher arrived here" in study_mod.LANTERN_EQUATION_TASK
          and "How a researcher arrived here" in study_mod.LANTERN_MATH_PARA_TASK)


def live_auth_hub_e2e() -> None:
    token = "tok_test_holistic_9911"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tempfile.mkdtemp(prefix="sabha-holistic-")
    hub = subprocess.Popen(
        [sys.executable, "-m", "sabha", "--demo", "--token", token, "--port", str(port), "--data", data],
        cwd=os.path.join(os.path.dirname(__file__), ".."),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                req = urllib.request.Request(base + "/api/studies", headers={"Authorization": f"Bearer {token}"})
                urllib.request.urlopen(req, timeout=2).read()
                break
            except Exception:
                time.sleep(0.4)

        def call_json(method: str, path: str, body=None, extra_headers=None):
            hdrs = {"Authorization": f"Bearer {token}", **(extra_headers or {})}
            raw_b = None
            if body is not None:
                hdrs["Content-Type"] = "application/json"
                raw_b = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(base + path, method=method, data=raw_b, headers=hdrs)
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw or b"{}"), r.headers

        # 1) Upload a real PDF via multipart/form-data
        pdf_bytes = make_minimal_pdf()
        mp_data, mp_ct = multipart_body("holistic_paper.pdf", pdf_bytes, {"question": "How fast is HolisticAttn?"})
        up_req = urllib.request.Request(
            base + "/api/studies/upload",
            method="POST",
            data=mp_data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": mp_ct},
        )
        with urllib.request.urlopen(up_req, timeout=60) as r:
            st = json.loads(r.read())
        sid = st["id"]
        check("pdf upload: created study id", sid.startswith("st_"), sid)

        for _ in range(50):
            st, _ = call_json("GET", f"/api/studies/{sid}")
            if st["status"] == "failed" or (st["status"] == "ready" and all(g["state"] not in ("working", "waiting") for g in st["guides"].values())):
                break
            time.sleep(0.35)
        check("pdf upload: paper & guides ready", st["status"] == "ready", st.get("error", ""))

        paper_doc, hdrs = call_json("GET", f"/api/studies/{sid}/paper", extra_headers={"Accept-Encoding": "gzip"})
        check("pdf upload: paper returns has_pdf & page_count=2",
              paper_doc.get("has_pdf") is True and paper_doc.get("page_count") == 2, str(paper_doc.get("page_count")))
        check("security headers: nosniff & no-referrer present",
              hdrs.get("X-Content-Type-Options") == "nosniff" and hdrs.get("Referrer-Policy") == "no-referrer")

        # 2) Verify auth-protected link paths (?token=...) work AND reject missing token!
        with urllib.request.urlopen(f"{base}/api/studies/{sid}/original?token={token}", timeout=30) as r:
            got_pdf = r.read()
            check("original.pdf: serves raw %PDF- with ?token=", got_pdf.startswith(b"%PDF-") and r.headers.get("Content-Type", "").startswith("application/pdf"))
        try:
            urllib.request.urlopen(f"{base}/api/studies/{sid}/original", timeout=10)
            check("original.pdf: rejects unauthenticated request", False)
        except urllib.error.HTTPError as e:
            check("original.pdf: rejects unauthenticated request (401)", e.code == 401)

        with urllib.request.urlopen(f"{base}/api/studies/{sid}/export.md?token={token}", timeout=30) as r:
            md_txt = r.read().decode("utf-8")
            check("export.md: works with ?token= auth", "Holistic" in md_txt or "Atlas" in md_txt)
        with urllib.request.urlopen(f"{base}/api/studies/{sid}/export.html?token={token}", timeout=30) as r:
            html_txt = r.read().decode("utf-8")
            check("export.html: works with ?token= auth", "<!doctype html>" in html_txt.lower())

        # 3) Upload a .docx with an embedded PNG figure -> verify figure asset serving & Lantern figure explanation
        docx_bytes = make_docx_with_figure(make_png(220, 160))
        mp2, ct2 = multipart_body("adaptive_mem.docx", docx_bytes)
        up2 = urllib.request.Request(
            base + "/api/studies/upload", method="POST", data=mp2,
            headers={"Authorization": f"Bearer {token}", "Content-Type": ct2},
        )
        with urllib.request.urlopen(up2, timeout=60) as r:
            st2 = json.loads(r.read())
        sid2 = st2["id"]
        for _ in range(50):
            st2, _ = call_json("GET", f"/api/studies/{sid2}")
            if st2["status"] in ("ready", "failed"):
                break
            time.sleep(0.3)
        p2, _ = call_json("GET", f"/api/studies/{sid2}/paper")
        figs2 = [x for x in (p2.get("paras") or []) if x.get("kind") == "fig"]
        check("docx upload: extracts embedded figure", len(figs2) == 1, str(figs2))
        if figs2:
            img_name = figs2[0]["img"]
            with urllib.request.urlopen(f"{base}/api/studies/{sid2}/asset/{img_name}?token={token}", timeout=20) as r:
                img_bytes = r.read()
                check("asset route: serves PNG figure with ?token=", img_bytes[:8] == b"\x89PNG\r\n\x1a\n")
            exp_fig, _ = call_json("POST", f"/api/studies/{sid2}/explain", {"i": figs2[0]["i"]})
            check("lantern: explains extracted figure", len(exp_fig.get("text") or "") > 10)

        # 4) Highlight-to-Ask selection parameter
        ans, _ = call_json("POST", f"/api/studies/{sid}/ask", {
            "guide": "lantern",
            "question": "Explain this highlight",
            "selection": "cuts compute by 4.2x while reaching 91.8% accuracy",
        })
        check("ask: accepts selection highlight cleanly", len(ans.get("answer") or "") > 5)

        # 5) Static ETag + 304 Not Modified + Gzip compression on large JS/JSON
        with urllib.request.urlopen(base + "/js/study.js", timeout=15) as r:
            etag = r.headers.get("ETag")
            check("static ETag: study.js returns ETag", bool(etag), str(etag))
        if etag:
            req304 = urllib.request.Request(base + "/js/study.js", headers={"If-None-Match": etag})
            try:
                urllib.request.urlopen(req304, timeout=15)
                check("static ETag: If-None-Match returns 304", False)
            except urllib.error.HTTPError as e:
                check("static ETag: If-None-Match returns 304", e.code == 304, str(e.code))

        # 6) Gzip compression check on JSON response >= 1 KB
        req_gz = urllib.request.Request(
            f"{base}/api/studies/{sid}/export.html?token={token}",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(req_gz, timeout=15) as r:
            check("gzip middleware: compresses HTML/JSON responses >= 1KB", r.headers.get("Content-Encoding") == "gzip",
                  str(r.headers.get("Content-Encoding")))

        # 7) Bad integer param returns clean 400 (not 500)
        try:
            call_json("GET", f"/api/exchanges/study/{sid}?limit=notanint")
            check("exchanges: bad int returns 400", False)
        except urllib.error.HTTPError as e:
            check("exchanges: bad int returns 400", e.code == 400, str(e.code))
    finally:
        hub.terminate()
        try:
            hub.wait(10)
        except Exception:
            hub.kill()


def main() -> int:
    unit_tests()
    live_auth_hub_e2e()
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {', '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
