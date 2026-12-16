"""Offline Markdown and standalone HTML report exporters for Sabha Study (Council)."""

from __future__ import annotations

import base64
import html as html_lib
from pathlib import Path

from . import study_docs


def render_markdown(st: dict, paper: dict, explains: dict, names: dict[str, str], roles: dict[str, str]) -> str:
    """Render a full Study analysis (Atlas, Vernier, Horizon, Lantern notes, figures) as Markdown."""
    p = st.get("paper") or {}
    title = p.get("title") or st.get("title") or "Research Document"
    lines = [f"# {title}", ""]
    if p.get("authors"):
        lines.append(f"**Authors:** {', '.join(p['authors'])}")
    if p.get("url"):
        lines.append(f"**Source:** {p['url']}")
    elif p.get("filename"):
        lines.append(f"**File:** {p['filename']}")
    if st.get("question"):
        lines.append(f"**Reader's Question:** {st['question']}")
    if p.get("n_words"):
        extra = f" · {p['page_count']} pages" if p.get("page_count") else ""
        extra += f" · {p['n_figures']} figures" if p.get("n_figures") else ""
        lines.append(f"**Length:** {p['n_words']:,} words · {p.get('n_paras', 0)} blocks{extra}")
    lines.append("")
    if p.get("abstract"):
        lines.extend(["## Abstract", "", p["abstract"], ""])

    for gid in ("atlas", "vernier", "horizon"):
        g = (st.get("guides") or {}).get(gid) or {}
        tour = g.get("tour") or []
        if not tour:
            continue
        lines.extend([f"## {names[gid]} — {roles[gid].capitalize()}", ""])
        for stop in tour:
            stitle = stop.get("title") or ""
            if stitle:
                lines.append(f"### {stitle}")
            kind = stop.get("kind") or "text"
            if kind == "value":
                lines.append(f"- **Value:** `{stop.get('value', '')}` — {stop.get('what', '')}")
                if stop.get("compare"):
                    lines.append(f"- **Compared with:** {stop['compare']}")
                if stop.get("say"):
                    lines.append("")
                    lines.append(stop["say"])
            elif kind == "idea":
                if stop.get("say"):
                    lines.append(stop["say"])
                if stop.get("why"):
                    lines.append(f"- **Why it could work:** {stop['why']}")
                if stop.get("try"):
                    lines.append(f"- **Smallest test:** {stop['try']}")
            elif kind == "list":
                for item in stop.get("items") or []:
                    lines.append(f"- {item}")
            elif kind == "fixes":
                for item in stop.get("items") or []:
                    lines.append(f"- **Limit:** {item.get('limit', '')} → **Workaround:** {item.get('fix', '')}")
            elif kind == "papers":
                for item in stop.get("items") or []:
                    meta = " · ".join(x for x in (item.get("date"), ", ".join(item.get("authors") or [])) if x)
                    lines.append(f"- [{item.get('title', 'Paper')}]({item.get('url', '')})" + (f" ({meta})" if meta else ""))
                    if item.get("why"):
                        lines.append(f"  - {item['why']}")
            elif stop.get("say"):
                lines.append(stop["say"])
            if stop.get("quote"):
                lines.append(f"\n> \"{stop['quote']}\"")
            lines.append("")

    if explains:
        lines.extend([f"## Lantern — Paragraph-by-Paragraph Notes ({len(explains)} explained)", ""])
        paras_by_i = {x["i"]: x for x in (paper.get("paras") or [])}
        for k in sorted(explains.keys(), key=lambda x: int(x) if str(x).isdigit() else 0):
            pi = int(k) if str(k).isdigit() else -1
            para = paras_by_i.get(pi)
            lbl = "Figure" if (para and para.get("kind") == "fig") else "Paragraph"
            lines.append(f"### {lbl} {pi + 1}")
            if para and para.get("text"):
                lines.append(f"> {para['text']}")
                lines.append("")
            lines.append(str(explains[k]))
            lines.append("")
    return "\n".join(lines).strip() + "\n"


def render_html(st: dict, paper: dict, explains: dict, assets_dir: Path, names: dict[str, str], roles: dict[str, str]) -> str:
    """Render a self-contained offline HTML report with embedded extracted figures."""
    p = st.get("paper") or {}
    md = render_markdown(st, paper, explains, names, roles)
    title = html_lib.escape(p.get("title") or st.get("title") or "Research Document")
    body_parts = [f"<h1>{title}</h1>"]
    meta_bits = []
    if p.get("authors"):
        meta_bits.append(html_lib.escape(", ".join(p["authors"])))
    if p.get("url"):
        u = html_lib.escape(p["url"])
        meta_bits.append(f'<a href="{u}" target="_blank" rel="noopener">{u}</a>')
    elif p.get("filename"):
        meta_bits.append(html_lib.escape(p["filename"]))
    if meta_bits:
        body_parts.append(f'<p class="meta">{" · ".join(meta_bits)}</p>')
    if p.get("abstract"):
        body_parts.append(f'<section class="card"><h2>Abstract</h2><p>{html_lib.escape(p["abstract"])}</p></section>')

    for gid, color in (("atlas", "#52A9FF"), ("vernier", "#3DD68C"), ("horizon", "#FF6BB5")):
        g = (st.get("guides") or {}).get(gid) or {}
        tour = g.get("tour") or []
        if not tour:
            continue
        cards = [f'<section class="card" style="border-top:3px solid {color}"><h2>{names[gid]} — {html_lib.escape(roles[gid])}</h2>']
        for stop in tour:
            cards.append(f'<div class="stop"><h3>{html_lib.escape(stop.get("title") or "")}</h3>')
            kind = stop.get("kind") or "text"
            if kind == "value":
                cards.append(f'<div class="val"><strong>{html_lib.escape(stop.get("value") or "")}</strong> — {html_lib.escape(stop.get("what") or "")}</div>')
                if stop.get("compare"):
                    cards.append(f'<p class="dim">Compared with: {html_lib.escape(stop["compare"])}</p>')
                if stop.get("say"):
                    cards.append(f'<p>{html_lib.escape(stop["say"])}</p>')
            elif kind == "idea":
                if stop.get("say"):
                    cards.append(f'<p>{html_lib.escape(stop["say"])}</p>')
                if stop.get("why"):
                    cards.append(f'<p class="dim"><b>Why it could work:</b> {html_lib.escape(stop["why"])}</p>')
                if stop.get("try"):
                    cards.append(f'<p class="dim"><b>Smallest test:</b> {html_lib.escape(stop["try"])}</p>')
            elif kind == "list":
                cards.append("<ul>" + "".join(f"<li>{html_lib.escape(str(x))}</li>" for x in (stop.get("items") or [])) + "</ul>")
            elif kind == "fixes":
                cards.append("<ul>" + "".join(f"<li><b>{html_lib.escape(x.get('limit',''))}</b> → {html_lib.escape(x.get('fix',''))}</li>" for x in (stop.get("items") or [])) + "</ul>")
            elif kind == "papers":
                cards.append("<ul>" + "".join(f'<li><a href="{html_lib.escape(x.get("url",""))}" target="_blank" rel="noopener">{html_lib.escape(x.get("title",""))}</a> — {html_lib.escape(x.get("why",""))}</li>' for x in (stop.get("items") or [])) + "</ul>")
            elif stop.get("say"):
                cards.append(f'<p>{html_lib.escape(stop["say"])}</p>')
            if stop.get("quote"):
                cards.append(f'<blockquote>{html_lib.escape(stop["quote"])}</blockquote>')
            cards.append("</div>")
        cards.append("</section>")
        body_parts.append("\n".join(cards))

    figs = [x for x in (paper.get("paras") or []) if x.get("kind") == "fig" and x.get("img")]
    if figs and assets_dir.is_dir():
        fparts = [f'<section class="card" style="border-top:3px solid #9E8CFC"><h2>Extracted Figures ({len(figs)})</h2>']
        budget = 4_000_000
        for f in figs[:16]:
            fp = assets_dir / f["img"]
            if not fp.is_file():
                continue
            raw = fp.read_bytes()
            if len(raw) > budget:
                continue
            budget -= len(raw)
            mime = study_docs.mime_for_asset(f["img"])
            b64 = base64.b64encode(raw).decode("ascii")
            cap = html_lib.escape(f.get("caption") or f.get("text") or "")
            fparts.append(
                f'<figure style="margin:14px 0"><img src="data:{mime};base64,{b64}" '
                f'style="max-width:100%;border-radius:10px;background:#fff;padding:6px" alt="{cap}">'
                + (f'<figcaption class="dim" style="margin-top:6px">{cap}</figcaption>' if cap else "")
                + "</figure>"
            )
        fparts.append("</section>")
        if len(fparts) > 2:
            body_parts.append("\n".join(fparts))

    if explains:
        paras_by_i = {x["i"]: x for x in (paper.get("paras") or [])}
        lparts = ['<section class="card" style="border-top:3px solid #FFB224"><h2>Lantern — Explained Paragraphs</h2>']
        for k in sorted(explains.keys(), key=lambda x: int(x) if str(x).isdigit() else 0):
            pi = int(k) if str(k).isdigit() else -1
            para = paras_by_i.get(pi)
            lbl = "Figure" if (para and para.get("kind") == "fig") else "Paragraph"
            lparts.append(f'<div class="stop"><h3>{lbl} {pi + 1}</h3>')
            if para and para.get("text"):
                lparts.append(f'<blockquote>{html_lib.escape(para["text"])}</blockquote>')
            lparts.append(f'<pre class="md">{html_lib.escape(str(explains[k]))}</pre></div>')
        lparts.append("</section>")
        body_parts.append("\n".join(lparts))

    raw_md = html_lib.escape(md)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — Sabha Study</title>
<style>
:root{{--bg:#0b0c10;--card:#13151d;--ink:#f3f4f7;--dim:#9ea3b0;--line:#252836;--link:#6bb6ff}}
@media(prefers-color-scheme:light){{:root{{--bg:#f6f7f9;--card:#fff;--ink:#111319;--dim:#5b6070;--line:#e3e5ec;--link:#1d6de0}}}}
body{{margin:0;padding:28px 18px 80px;background:var(--bg);color:var(--ink);font:16px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif}}
main{{max-width:860px;margin:0 auto}} h1{{font-size:clamp(24px,4vw,36px);line-height:1.18;margin:0 0 10px}}
.meta{{color:var(--dim);font-size:14px;margin:0 0 22px}} a{{color:var(--link)}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px 20px;margin:0 0 18px}}
.card h2{{margin:0 0 12px;font-size:20px}} .stop{{padding:12px 0;border-top:1px solid var(--line)}} .stop:first-of-type{{border-top:0;padding-top:0}}
.stop h3{{margin:0 0 6px;font-size:16.5px}} .val strong{{font-size:24px;color:#3DD68C}} .dim{{color:var(--dim);font-size:14px}}
blockquote{{margin:8px 0;padding:8px 14px;border-left:3px solid var(--line);color:var(--dim);font-style:italic}}
pre.md{{white-space:pre-wrap;font:14.5px/1.6 inherit;margin:8px 0 0}}
</style></head><body><main>
{"".join(body_parts)}
<details class="card"><summary>Raw Markdown</summary><pre class="md">{raw_md}</pre></details>
</main></body></html>"""
