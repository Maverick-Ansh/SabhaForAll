"""Sabha In-House SOTA Web Search Engine & Front-Head Decision Model.

100% self-contained (Python standard library + built-in sqlite3), zero paid API keys required,
and zero external reader-proxy dependencies.

Architecture:
  0) Front-Head Query Router (`DecisionHead.route`)
       Classifies intent (shopping | research_paper | ml_models | code_docs |
       troubleshooting | news_live | factual_entity | general_web), freshness need,
       core entities, and selects the optimal in-house provider mix & weights.

  1) Resilient In-House Provider Mesh (12 zero-key direct sources + circuit breaker)
       local_index (SQLite FTS5), ddg_lite, ddg_html, bing_web, yahoo_web,
       news_rss (Google/Bing News RSS), arxiv, openalex, github, huggingface,
       stackexchange, wikipedia, reddit, hn.
       Automatic per-provider latency & failure circuit breaker avoids dead/throttled sources.

  2) Stage-1 Pre-Fetch Decision Head (`DecisionHead.triage_candidates`)
       Scores every candidate URL (0.0-1.0) BEFORE fetching using BM25 + entity coverage,
       domain authority & learned in-house domain reputation, spam/SEO-farm/paywall/URL
       hygiene detectors, intent-domain alignment, cross-engine consensus, and optional
       local GPU neural re-ranking (Qwen3.5 reader). Assigns `fetch` | `snippet_only` | `drop`
       with explicit human-readable reasons.

  3) In-House Smart Content & Hydration Extractor (`fetch_and_extract`)
       Pure-Python fetcher with gzip/deflate decoding, schema.org JSON-LD extraction,
       modern SPA hydration extraction (`__NEXT_DATA__`, `__NUXT__`, `__INITIAL_STATE__`),
       and readability-style main-content DOM density scoring (strips nav/cookies/ads).

  4) Stage-2 Post-Fetch Content Utility Judge (`DecisionHead.judge_page`)
       Inspects EVERY fetched page BEFORE synthesis or indexing. Detects and rejects:
         - bot_challenge_or_js_wall (Cloudflare/CAPTCHA/JS-required shells)
         - paywall_or_login_wall (subscribe/sign-in teasers)
         - thin_or_empty (too little prose after boilerplate stripping)
         - boilerplate_or_seo_slop (high link/menu ratio, affiliate/keyword spam)
         - off_topic_mismatch (clickbait title with missing query entities in body)
         - near_duplicate (64-bit SimHash Hamming distance <= 6)
         - stale_for_live_query (old year on a live query)
       Assigns `high_value` | `usable` | `useless` + `utility_score` (0.0-1.0).
       Automatically triggers Adaptive Backfill from reserve candidates when pages are useless!

  5) Query-Aware BM25 Passage Slicer (`extract_best_passages`)
       Splits clean page text into overlapping semantic passages and picks the highest-signal
       passages (BM25 + entity match + numeric/price/date density) instead of naive `text[:1300]`.

  6) Persistent In-House Search Index & Domain Reputation (`LocalSearchIndex`)
       SQLite FTS5 BM25 index of verified high-value pages + learned domain reputation table
       (`high_value_count`, `useless_count`, `avg_utility`, `avg_ms`) stored in
       `<data>/search_index.sqlite`.
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import html
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from pathlib import Path

from . import webtools

log = logging.getLogger("sabha.search_engine")

# ---------------------------------------------------------------- Constants & Domain Priors

INTENTS = (
    "shopping",
    "research_paper",
    "ml_models",
    "code_docs",
    "troubleshooting",
    "news_live",
    "factual_entity",
    "general_web",
)

_SHOPPING_RX = re.compile(
    r"\b(price|prices|cheapest|best\s+deal|deals?|buy|discount|coupon|offer|offers|cost|budget|"
    r"under\s*(?:₹|\$|rs\.?|inr|usd)?\s*\d|amazon|flipkart|croma|bestbuy|walmart|macbook|iphone|"
    r"laptop|headphones?|monitor|gpu|rtx|flight|hotel|apartment|rent|compare\s+prices?|in\s+stock|"
    r"boiler|stopwatch|watch|earbuds|phone|tablet|keyboard|mouse|ssd|ram|chair|desk)\b",
    re.I,
)
_PAPER_RX = re.compile(
    r"\b(arxiv|paper|papers|preprint|theorem|proof|ablation|citation|survey|NeurIPS|ICML|ICLR|"
    r"CVPR|ACL|EMNLP|AAAI|world\s+model|diffusion|jepa|transformer|attention|state\s+space|mamba|"
    r"grpo|rlhf|dpo|ebm|energy[- ]based|variational|latent\s+space)\b",
    re.I,
)
_ML_MODEL_RX = re.compile(
    r"\b(huggingface|hf\s+hub|weights|checkpoint|gguf|awq|gptq|fp8|lora|vllm|ollama|sglang|"
    r"qwen\d*|llama[- ]?\d|deepseek|mistral|gemma|phi[- ]?\d|claude|gemini|gpt[- ]?\d|kimi|glm|"
    r"open[- ]weights|benchmark|leaderboard|mmlu|swe[- ]bench|livecodebench|gpqa|math[- ]?500|tokens/s)\b",
    re.I,
)
_TROUBLESHOOT_RX = re.compile(
    r"\b(error|exception|traceback|failed|failing|cannot|doesn't\s+work|not\s+working|fix|bug|"
    r"segfault|oom|cuda\s+out\s+of\s+memory|module\s+not\s+found|importerror|typeerror|valueerror|"
    r"syntaxerror|http\s+[45]\d\d|timeout|crash|hangs|permission\s+denied|nxdomain)\b",
    re.I,
)
_CODE_DOCS_RX = re.compile(
    r"\b(github|repo|repository|library|package|sdk|api|docs|documentation|python|rust|typescript|"
    r"javascript|pytorch|jax|triton|cuda|fastapi|aiohttp|docker|kubernetes|git|pip|npm|cli|install|"
    r"tutorial|example|how\s+to\s+(?:implement|build|use|configure|deploy))\b",
    re.I,
)
_NEWS_RX = re.compile(
    r"\b(latest|breaking|today|yesterday|this\s+week|this\s+month|announcement|announced|"
    r"news|launched|just\s+released|update|acquisition|funding|valuation|election|earnings|stock\s+price)\b",
    re.I,
)
_FACTUAL_RX = re.compile(
    r"^(?:who\s+(?:is|was)|what\s+(?:is|are|was)|when\s+(?:did|was)|where\s+is|define|history\s+of|"
    r"capital\s+of|population\s+of|formula\s+for|meaning\s+of)\b",
    re.I,
)

# Authoritative domains (boosted by intent)
_HIGH_TRUST_DOMAINS = {
    "arxiv.org": 0.96, "openreview.net": 0.94, "aclanthology.org": 0.93, "proceedings.neurips.cc": 0.94,
    "proceedings.mlr.press": 0.93, "nature.com": 0.92, "science.org": 0.92, "semanticscholar.org": 0.88,
    "openalex.org": 0.88, "github.com": 0.93, "huggingface.co": 0.93, "pytorch.org": 0.93,
    "docs.python.org": 0.95, "developer.mozilla.org": 0.95, "stackoverflow.com": 0.90,
    "stackexchange.com": 0.88, "wikipedia.org": 0.87, "en.wikipedia.org": 0.88, "pypi.org": 0.88,
    "npmjs.com": 0.86, "openai.com": 0.90, "anthropic.com": 0.90, "deepmind.google": 0.92,
    "ai.meta.com": 0.91, "blog.google": 0.89, "nvidia.com": 0.89, "developer.nvidia.com": 0.91,
    "reuters.com": 0.89, "apnews.com": 0.89, "bbc.com": 0.86, "techcrunch.com": 0.82,
    "arstechnica.com": 0.86, "theverge.com": 0.80, "wired.com": 0.78, "lwn.net": 0.90,
    "news.ycombinator.com": 0.80, "reddit.com": 0.78, "rtings.com": 0.89, "gsmarena.com": 0.87,
    "notebookcheck.net": 0.88, "tomshardware.com": 0.84, "anandtech.com": 0.88, "wirecutter.com": 0.85,
    "amazon.in": 0.84, "amazon.com": 0.84, "flipkart.com": 0.84, "croma.com": 0.83,
    "reliancedigital.in": 0.82, "bestbuy.com": 0.84, "walmart.com": 0.82, "apple.com": 0.90,
}

# Known low-utility / SEO farm / login-wall / scraper-mirror / spam domains
_SPAM_OR_WALL_DOMAINS = frozenset({
    "pinterest.com", "in.pinterest.com", "facebook.com", "m.facebook.com", "instagram.com",
    "tiktok.com", "linkedin.com", "quora.com", "brainly.in", "brainly.com", "chegg.com",
    "coursehero.com", "scribd.com", "slideshare.net", "studocu.com", "academia.edu",
    "researchgate.net", "w3schools.in", "geeksforgeeks.org",  # geeksforgeeks ok only for code; handled subtly below
    "toppr.com", "byjus.com", "vedantu.com", "doubtnut.com", "answers.com", "ask.com",
    "ehow.com", "wikihow.com", "buzzfeed.com", "boredpanda.com", "msn.com",
    "retailmenot.com", "coupondunia.in", "grabon.in", "desidime.com", "cashkaro.com",
    "pricehistoryapp.com", "smartprix.com", "91mobiles.com", "mysmartprice.com",
    "medium.com",  # frequent paywall — penalized slightly, not hard-dropped
    "wsj.com", "ft.com", "economist.com", "bloomberg.com", "nytimes.com", "washingtonpost.com",
    "barrons.com", "theinformation.com", "seekingalpha.com",
})

_HARD_LOW_VALUE_DOMAINS = frozenset({
    "pinterest.com", "in.pinterest.com", "facebook.com", "m.facebook.com", "instagram.com",
    "tiktok.com", "chegg.com", "coursehero.com", "scribd.com", "studocu.com",
    "answers.com", "ask.com", "retailmenot.com", "coupondunia.in", "grabon.in", "cashkaro.com",
    "brainly.in", "brainly.com", "doubtnut.com",
})

_PAYWALL_DOMAINS = frozenset({
    "wsj.com", "ft.com", "economist.com", "bloomberg.com", "nytimes.com", "washingtonpost.com",
    "barrons.com", "theinformation.com", "seekingalpha.com", "hbr.org", "statista.com",
})

_BAD_URL_PATH_RX = re.compile(
    r"(?:/(?:tag|tags|category|categories|author|login|signin|signup|register|cart|checkout|"
    r"account|privacy|terms|cookie|sitemap|feed|rss|amp|share|redirect|out|go|click)/|"
    r"[?&](?:sort=|filter=|page=[3-9]|page=\d{2}|s=|search=))",
    re.I,
)

# Useless page detection patterns (Stage 2 Post-Fetch Judge)
_BOT_WALL_RX = re.compile(
    r"(?:verify\s+you\s+are\s+(?:a\s+)?human|attention\s+required\s*!?\s*\|\s*cloudflare|"
    r"checking\s+if\s+the\s+site\s+connection\s+is\s+secure|enable\s+javascript\s+and\s+cookies|"
    r"please\s+turn\s+javascript\s+on|please\s+enable\s+cookies|access\s+denied|"
    r"request\s+blocked|unusual\s+traffic\s+from\s+your\s+computer|are\s+you\s+a\s+robot|"
    r"captcha\s+challenge|perimeterx|datadome|bot\s+detection|just\s+a\s+moment\.\.\.|"
    r"pardon\s+our\s+interruption|403\s+forbidden|429\s+too\s+many\s+requests|"
    r"sorry,\s+you\s+have\s+been\s+blocked|ray\s+id:\s*[0-9a-f]{12,})",
    re.I,
)
_PAYWALL_TEXT_RX = re.compile(
    r"(?:subscribe\s+to\s+(?:continue\s+)?read(?:ing)?|already\s+a\s+subscriber\?\s*sign\s+in|"
    r"create\s+a\s+free\s+account\s+to\s+(?:continue|read)|this\s+article\s+is\s+for\s+subscribers\s+only|"
    r"unlock\s+this\s+article|you\s+have\s+reached\s+your\s+(?:monthly\s+)?limit\s+of\s+free\s+articles|"
    r"member[- ]only\s+story|sign\s+in\s+to\s+view\s+full\s+content|paywall|"
    r"continue\s+reading\s+with\s+a\s+subscription|start\s+your\s+free\s+trial\s+to\s+read)",
    re.I,
)
_SEO_SLOP_RX = re.compile(
    r"(?:as\s+an\s+amazon\s+associate\s+i\s+earn|we\s+may\s+earn\s+a\s+commission|"
    r"affiliate\s+links?\s+in\s+this\s+post|click\s+here\s+to\s+check\s+price|"
    r"in\s+this\s+comprehensive\s+ultimate\s+guide\s+we\s+will\s+explore|"
    r"top\s+\d+\s+best\s+.{3,40}\s+(?:reviewed|buying\s+guide)\s+20\d\d)",
    re.I,
)

_STOP = webtools._STOP | frozenset({
    "best", "top", "good", "great", "new", "latest", "2024", "2025", "2026",
    "review", "reviews", "compare", "comparison", "guide", "india", "usa",
})

_UA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "DNT": "1",
}


# ---------------------------------------------------------------- Utilities (Tokenization, BM25, SimHash)

def _tokens(text: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9.+_-]{1,}", text or "")]


def _content_terms(text: str) -> list[str]:
    out, seen = [], set()
    for t in _tokens(text):
        t = t.strip(".-_")
        if len(t) > 1 and t not in _STOP and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _extract_entities(query: str) -> list[str]:
    """Extract high-signal core entities (brand/model/SKU/version/domain terms) from query."""
    ents: list[str] = []
    # Quoted phrases first
    for m in re.findall(r'"([^"]{2,60})"', query or ""):
        ents.append(m.strip().lower())
    # Alphanumeric model/version tokens (e.g. qwen3.5, rtx4090, gpt-4o, m4, 2402.03300, wh-1000xm5)
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9.+_-]*", query or ""):
        lo = tok.strip(".-_").lower()
        if len(lo) < 2 or lo in _STOP:
            continue
        is_special = bool(
            re.search(r"[a-z]\d|\d[a-z]|[.+_-]", lo)
            or (tok[0].isupper() and len(lo) >= 3)
            or len(lo) >= 5
        )
        if is_special and lo not in ents:
            ents.append(lo)
    # Fallback to content terms
    for t in _content_terms(query):
        if t not in ents:
            ents.append(t)
    return ents[:10]


def bm25_score(query_terms: list[str], doc_text: str, *, avg_len: float = 120.0, k1: float = 1.5, b: float = 0.75) -> float:
    """Fast single-document BM25 approximation normalized to ~[0, 1]."""
    if not query_terms or not doc_text:
        return 0.0
    toks = _tokens(doc_text)
    if not toks:
        return 0.0
    dl = len(toks)
    tf_map: dict[str, int] = {}
    for t in toks:
        tf_map[t] = tf_map.get(t, 0) + 1
    raw = 0.0
    doc_low = doc_text.lower()
    for qt in query_terms:
        tf = tf_map.get(qt, 0)
        if tf == 0 and len(qt) >= 4 and qt in doc_low:
            tf = 1  # substring match for hyphenated/compound tokens (e.g. "qwen3" in "qwen3.5")
        if tf > 0:
            raw += (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / max(20.0, avg_len))))
    max_possible = max(1.0, len(query_terms) * (k1 + 0.6))
    return min(1.0, raw / max_possible)


def simhash64(text: str) -> int:
    """64-bit SimHash fingerprint on 3-word shingles for instant near-duplicate detection."""
    toks = _tokens(text)[:600]
    if len(toks) < 6:
        return 0
    v = [0] * 64
    for i in range(len(toks) - 2):
        shingle = f"{toks[i]} {toks[i + 1]} {toks[i + 2]}".encode("utf-8", "ignore")
        h = int.from_bytes(hashlib.blake2b(shingle, digest_size=8).digest(), "big")
        for bit in range(64):
            v[bit] += 1 if (h >> bit) & 1 else -1
    out = 0
    for bit in range(64):
        if v[bit] > 0:
            out |= (1 << bit)
    return out


def hamming64(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _http_get(url: str, *, timeout: float = 14.0, max_bytes: int = 3_500_000, headers: dict | None = None) -> tuple[bytes, str, str, int]:
    """Direct HTTP GET with automatic gzip/deflate decoding and status code return."""
    hdrs = {**_UA_HEADERS, **(headers or {})}
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(max_bytes)
            enc = (r.headers.get("Content-Encoding") or "").lower()
            if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            elif "deflate" in enc:
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    try:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                    except zlib.error:
                        pass
            return raw, (r.headers.get("Content-Type") or ""), r.geturl(), int(getattr(r, "status", 200) or 200)
    except urllib.error.HTTPError as e:
        raise webtools.WebError(f"HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise webtools.WebError(str(getattr(e, "reason", e))[:120]) from None


# ---------------------------------------------------------------- In-House Readability + Hydration Extractor

class _ReadabilityParser(HTMLParser):
    """DOM-aware main-content extractor: strips nav/footer/cookie/sidebar boilerplate, preserves structure."""

    SKIP_TAGS = frozenset({
        "script", "style", "noscript", "svg", "nav", "footer", "form", "button",
        "iframe", "template", "select", "aside", "dialog", "canvas", "audio", "video",
        "annotation", "annotation-xml",
    })
    BOILER_CLASS_RX = re.compile(
        r"(?:^|\s)(?:nav|navbar|site-header|page-header|site-footer|page-footer|footer|sidebar|side-bar|"
        r"menu|breadcrumb|breadcrumbs|cookie|cookie-banner|consent|gdpr|popup|modal|newsletter|"
        r"subscribe-box|promo|advert|ad-slot|sponsor|social-share|share-buttons|related-posts|"
        r"recommended|comment-form|pagination|toolbar|ltx_page_footer|ltx_page_navbar|ltx_bibliography)(?=$|\s)",
        re.I,
    )
    MAIN_CLASS_RX = re.compile(
        r"(?:^|\s)(?:article|post-content|entry-content|main-content|story-body|markdown-body|"
        r"prose|documentation|doc-content|product-detail|pdp|spec|readme|answer|postcell|"
        r"ltx_document|ltx_page_main|md-content|rst-content)(?=$|\s)",
        re.I,
    )

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._in_title = False
        self._skip_tag: str | None = None
        self._skip_depth = 0
        self._main_tag: str | None = None
        self._main_depth = 0
        self._in_link = 0
        self.total_chars = 0
        self.link_chars = 0
        self.main_chunks: list[str] = []
        self.all_chunks: list[str] = []

    def _emit(self, txt: str) -> None:
        self.all_chunks.append(txt)
        if self._main_depth > 0:
            self.main_chunks.append(txt)

    def handle_starttag(self, tag: str, attrs):
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth += 1
            return
        a = dict(attrs)
        cls_id = f"{a.get('class') or ''} {a.get('id') or ''} {a.get('role') or ''}"
        if tag == "title":
            self._in_title = True
            return
        if tag == "math":
            if a.get("alttext"):
                self._emit(f" ${html.unescape(a['alttext'])}$ ")
            self._skip_tag, self._skip_depth = tag, 1
            return
        if tag in self.SKIP_TAGS or (tag in ("div", "section", "ul", "header") and self.BOILER_CLASS_RX.search(cls_id)):
            self._skip_tag, self._skip_depth = tag, 1
            return
        if self._main_tag is not None:
            if tag == self._main_tag:
                self._main_depth += 1
        elif tag in ("main", "article") or (tag in ("div", "section") and self.MAIN_CLASS_RX.search(cls_id)):
            self._main_tag, self._main_depth = tag, 1
        if tag == "a":
            self._in_link += 1
        elif tag in ("h1", "h2", "h3", "h4"):
            self._emit("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in ("p", "div", "section", "article", "tr", "br", "blockquote", "pre", "dt", "dd"):
            self._emit("\n")
        elif tag == "li":
            self._emit("\n- ")
        elif tag in ("td", "th"):
            self._emit(" | ")

    def handle_endtag(self, tag: str):
        if tag == "title":
            self._in_title = False
            return
        if self._skip_tag is not None:
            if tag == self._skip_tag:
                self._skip_depth -= 1
                if self._skip_depth <= 0:
                    self._skip_tag = None
                    self._skip_depth = 0
            return
        if tag == "a" and self._in_link > 0:
            self._in_link -= 1
        if self._main_tag is not None and tag == self._main_tag:
            self._main_depth -= 1
            if self._main_depth <= 0:
                self._main_tag = None
                self._main_depth = 0
        if tag in ("h1", "h2", "h3", "h4", "p", "tr", "table", "li", "blockquote", "pre"):
            self._emit("\n")

    def handle_data(self, data: str):
        if self._in_title:
            self.title += data
            return
        if self._skip_tag is not None:
            return
        s = data.strip()
        if s:
            self.total_chars += len(s)
            if self._in_link > 0:
                self.link_chars += len(s)
        self._emit(data)


_NEXT_DATA_RX = re.compile(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S)
_INIT_STATE_RX = re.compile(
    r"(?:window\.__INITIAL_STATE__|window\.__NUXT__|window\.__PRELOADED_STATE__)\s*=\s*(\{.*?\})\s*;\s*</script>",
    re.I | re.S,
)


def _walk_hydration_json(obj, texts: list[str], offers: list[dict], domain: str, url: str, depth: int = 0) -> None:
    """Recursively harvest real prose & product prices from SPA hydration JSON (__NEXT_DATA__ etc.)."""
    if depth > 8 or len(texts) > 80:
        return
    if isinstance(obj, list):
        for item in obj[:40]:
            _walk_hydration_json(item, texts, offers, domain, url, depth + 1)
    elif isinstance(obj, dict):
        # Product/Offer-like dict?
        keys = {k.lower() for k in obj.keys()}
        if any(k in keys for k in ("price", "sellingprice", "finalprice", "saleprice", "offerprice")):
            raw_p = None
            for k in ("finalPrice", "sellingPrice", "salePrice", "offerPrice", "price", "discountedPrice"):
                if obj.get(k) is not None and not isinstance(obj.get(k), (dict, list)):
                    raw_p = obj[k]
                    break
            cur = str(obj.get("currency") or obj.get("priceCurrency") or "").upper()
            pval, cur = webtools.parse_price(raw_p, cur)
            if pval is not None and pval > 1:
                title = str(obj.get("title") or obj.get("name") or obj.get("productTitle") or "").strip()[:160]
                if title or domain:
                    offers.append({
                        "title": title,
                        "merchant": domain,
                        "price": pval,
                        "currency": cur,
                        "price_raw": f"{cur} {pval:,.2f}".strip(),
                        "in_stock": True if str(obj.get("inStock", obj.get("available", True))).lower() not in ("false", "0", "outofstock") else False,
                        "rating": obj.get("rating") or obj.get("averageRating"),
                        "review_count": obj.get("reviewCount") or obj.get("ratingCount"),
                        "url": url,
                        "verified_via": "hydration_json",
                    })
        for k, v in obj.items():
            kl = k.lower()
            if isinstance(v, str) and len(v) >= 60 and kl in (
                "body", "articlebody", "content", "description", "summary", "text",
                "abstract", "excerpt", "markdown", "headline", "title", "subtitle",
            ):
                clean = webtools._strip(v)
                if len(clean) >= 50 and clean not in texts:
                    texts.append(clean[:2000])
            elif isinstance(v, (dict, list)):
                _walk_hydration_json(v, texts, offers, domain, url, depth + 1)


def extract_hydration_data(raw_html: str, url: str = "") -> tuple[str, list[dict]]:
    """Extract prose & offers from JSON-LD articleBody and SPA hydration scripts without any external proxy."""
    domain = webtools.domain_of(url)
    texts: list[str] = []
    offers: list[dict] = []

    # 1) JSON-LD Article / FAQ / Product descriptions
    for m in webtools._JSONLD_BLOCK.finditer(raw_html[:500_000]):
        try:
            obj = json.loads(m.group(1).strip())
        except ValueError:
            continue
        _walk_hydration_json(obj, texts, offers, domain, url)

    # 2) __NEXT_DATA__ / __INITIAL_STATE__ / __NUXT__
    for rx in (_NEXT_DATA_RX, _INIT_STATE_RX):
        m = rx.search(raw_html[:900_000])
        if not m:
            continue
        try:
            obj = json.loads(m.group(1).strip())
        except ValueError:
            continue
        _walk_hydration_json(obj, texts, offers, domain, url)

    return webtools.tidy("\n\n".join(texts[:30])), offers[:5]


def extract_main_content(raw_html: str, url: str = "") -> dict:
    """In-house Readability + JSON-LD + SPA Hydration extractor. Zero external proxies."""
    structured = webtools.extract_structured(raw_html, url)
    hyd_text, hyd_offers = extract_hydration_data(raw_html, url)
    if not structured.get("offers") and hyd_offers:
        structured["offers"] = hyd_offers

    p = _ReadabilityParser()
    try:
        p.feed(raw_html)
        p.close()
    except Exception:
        pass

    main_txt = webtools.tidy("".join(p.main_chunks))
    all_txt = webtools.tidy("".join(p.all_chunks))
    # Prefer <main>/<article> if substantial, else full cleaned DOM, else hydration rescue
    if len(main_txt) >= 320 and (len(all_txt) == 0 or len(main_txt) >= len(all_txt) * 0.22):
        text = main_txt
        via = "inhouse_main"
    elif len(all_txt) >= 220:
        text = all_txt
        via = "inhouse_dom"
    else:
        text = all_txt
        via = "inhouse_dom"

    if len(hyd_text) > len(text) + 200:
        text = (hyd_text + ("\n\n" + text if text else "")).strip()
        via = "inhouse_hydration"
    elif hyd_text and len(text) < 400:
        text = (text + "\n\n" + hyd_text).strip()
        via = "inhouse_hydration"

    # Strip boilerplate one-liners (short cookie/share/menu lines)
    clean_lines = []
    for ln in text.split("\n"):
        s = ln.strip()
        if not s:
            clean_lines.append("")
            continue
        if len(s) < 28 and re.match(
            r"^(?:skip\s+to|sign\s+in|log\s+in|subscribe|menu|search|share|tweet|pin\s+it|"
            r"accept\s+all|reject\s+all|cookie\s+settings|back\s+to\s+top|read\s+more|advertisement)$",
            s, re.I,
        ):
            continue
        clean_lines.append(ln)
    text = webtools.tidy("\n".join(clean_lines))

    # arXiv /abs/ pages: ensure abstract & title are never clipped by layout quirks
    if "arxiv.org" in url and len(text) < 400:
        ab_m = re.search(r'<blockquote[^>]+class=["\'][^"\']*abstract[^"\']*["\'][^>]*>(.*?)</blockquote>', raw_html, re.S | re.I)
        ti_m = re.search(r'<h1[^>]+class=["\'][^"\']*title[^"\']*["\'][^>]*>(.*?)</h1>', raw_html, re.S | re.I)
        parts = []
        if ti_m:
            parts.append(re.sub(r"^Title:\s*", "", webtools._strip(ti_m.group(1)), flags=re.I))
        if ab_m:
            parts.append(re.sub(r"^Abstract:\s*", "", webtools._strip(ab_m.group(1)), flags=re.I))
        if parts:
            text = "\n\n".join(parts)
            via = "inhouse_arxiv_abs"

    link_ratio = (p.link_chars / max(1, p.total_chars)) if p.total_chars else 0.0
    title = webtools.tidy(p.title)
    if not structured.get("offers") and text and webtools.domain_of(url) not in (
        "github.com", "huggingface.co", "arxiv.org", "openalex.org", "zenodo.org",
        "stackoverflow.com", "en.wikipedia.org", "wikipedia.org", "geeksforgeeks.org",
    ):
        structured["offers"] = webtools.extract_prices_from_text(text, url, title)

    return {
        "title": title[:200],
        "text": text,
        "date": structured.get("date") or "",
        "offers": structured.get("offers") or [],
        "link_ratio": round(link_ratio, 3),
        "via": via,
    }


def fetch_and_extract(url: str, *, timeout: float = 15.0, max_chars: int = 12000) -> dict:
    """Fetch any live URL directly with Sabha's in-house extractor (HTML, SPA Hydration, PDF, plain text)."""
    t0 = time.time()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    dom = webtools.domain_of(url)
    try:
        # arXiv links -> try clean arXiv HTML first; if unavailable/placeholder (<600 chars), cleanly fall back to /abs/{id}
        m = webtools.ARXIV_ID.search(url) if "arxiv.org" in url else None
        if m:
            aid = m.group(1) + (m.group(2) or "")
            raw, ctype, final, status = b"", "", url, 0
            try:
                raw, ctype, final, status = _http_get(f"https://arxiv.org/html/{aid}", timeout=timeout)
                if len(raw) < 1500 or b"No HTML for" in raw or b"HTML is not available" in raw:
                    raw = b""
            except webtools.WebError:
                raw = b""
            if not raw:
                raw, ctype, final, status = _http_get(f"https://arxiv.org/abs/{aid}", timeout=timeout)
        else:
            raw, ctype, final, status = _http_get(url, timeout=timeout)
        ms = int((time.time() - t0) * 1000)
        if raw[:5] == b"%PDF-" or "pdf" in ctype.lower():
            txt = webtools.tidy(webtools.pdf_to_text(raw))
            title = os.path.basename(urllib.parse.urlparse(final).path)
            aid = webtools.ARXIV_ID.search(final) if "arxiv.org" in final else None
            return {
                "url": url, "final_url": final, "domain": dom, "title": title,
                "date": webtools.arxiv_month(aid.group(1)) if aid else "",
                "text": txt[:max_chars], "offers": [], "link_ratio": 0.0,
                "via": "inhouse_pdf", "status": status, "latency_ms": ms, "ok": bool(txt),
            }
        if "html" in ctype.lower() or raw.lstrip()[:1] == b"<":
            page = raw.decode("utf-8", "replace")
            ex = extract_main_content(page, final)
            return {
                "url": url, "final_url": final, "domain": dom, "title": ex["title"],
                "date": ex["date"], "text": ex["text"][:max_chars], "offers": ex["offers"],
                "link_ratio": ex["link_ratio"], "via": ex["via"], "status": status,
                "latency_ms": ms, "ok": bool(ex["text"] or ex["offers"]),
            }
        txt = webtools.tidy(raw.decode("utf-8", "replace"))
        return {
            "url": url, "final_url": final, "domain": dom, "title": "",
            "date": "", "text": txt[:max_chars], "offers": [], "link_ratio": 0.0,
            "via": "inhouse_plain", "status": status, "latency_ms": ms, "ok": bool(txt),
        }
    except webtools.WebError as e:
        return {
            "url": url, "final_url": url, "domain": dom, "title": "", "date": "",
            "text": "", "offers": [], "link_ratio": 0.0, "via": "error",
            "status": 0, "error": str(e)[:120], "latency_ms": int((time.time() - t0) * 1000), "ok": False,
        }


# ---------------------------------------------------------------- Query-Aware BM25 Passage Slicer

def extract_best_passages(query: str, text: str, *, max_chars: int = 1600, chunk_chars: int = 520) -> str:
    """Slice a cleaned page into overlapping passages and select the highest-BM25/entity-signal chunks."""
    clean = (text or "").strip()
    if len(clean) <= max_chars:
        return clean
    q_terms = _content_terms(query)
    entities = _extract_entities(query)

    # Split into natural paragraphs and group into ~chunk_chars passages
    paras = [p.strip() for p in re.split(r"\n{2,}", clean) if p.strip()]
    passages: list[tuple[int, str]] = []
    cur = ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > chunk_chars:
            passages.append((len(passages), cur))
            cur = p[:chunk_chars]
        else:
            cur = f"{cur}\n\n{p}" if cur else p[:chunk_chars]
    if cur:
        passages.append((len(passages), cur))
    if len(passages) <= 2:
        return clean[:max_chars]

    scored: list[tuple[float, int, str]] = []
    for idx, psg in passages:
        lo = psg.lower()
        sc = bm25_score(q_terms, psg, avg_len=85.0)
        ent_hits = sum(1 for e in entities if e in lo) / max(1, len(entities))
        # Bonus for concrete numbers/prices/benchmarks/dates/tables
        has_concrete = 0.14 if re.search(r"(?:₹|\$|€|£|\d+\.\d+%|\b202[4-6]\b|\|.*\|)", psg) else 0.0
        # Slight lead bonus for first passage (context/summary)
        lead_bonus = 0.08 if idx == 0 else 0.0
        total = 0.55 * sc + 0.35 * ent_hits + has_concrete + lead_bonus
        scored.append((total, idx, psg))

    scored.sort(key=lambda x: -x[0])
    chosen: list[tuple[int, str]] = []
    used = 0
    for _sc, idx, psg in scored:
        if used + len(psg) + 8 > max_chars and chosen:
            continue
        chosen.append((idx, psg))
        used += len(psg) + 8
        if used >= max_chars * 0.85 or len(chosen) >= 4:
            break
    chosen.sort(key=lambda x: x[0])  # restore reading order
    return "\n\n[…]\n\n".join(psg for _, psg in chosen)[:max_chars]


# ---------------------------------------------------------------- Persistent Local FTS5 Index & Domain Reputation

class LocalSearchIndex:
    """In-house persistent SQLite FTS5 web index + learned domain reputation memory."""

    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _conn(self):
        c = sqlite3.connect(str(self.path), timeout=10.0)
        c.row_factory = sqlite3.Row
        return contextlib.closing(c)

    def _init_db(self) -> None:
        with self._lock, self._conn() as c:
            with c:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("""
                    CREATE TABLE IF NOT EXISTS pages (
                        url_norm TEXT PRIMARY KEY,
                        url TEXT NOT NULL,
                        domain TEXT NOT NULL,
                        title TEXT NOT NULL,
                        date TEXT DEFAULT '',
                        content TEXT NOT NULL,
                        snippet TEXT DEFAULT '',
                        offers_json TEXT DEFAULT '[]',
                        utility REAL DEFAULT 0.5,
                        simhash TEXT DEFAULT '0',
                        fetched_ts REAL NOT NULL
                    )
                """)
                c.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
                        url_norm UNINDEXED,
                        title,
                        content,
                        domain,
                        tokenize='porter unicode61'
                    )
                """)
                c.execute("""
                    CREATE TABLE IF NOT EXISTS domain_rep (
                        domain TEXT PRIMARY KEY,
                        high_value_n INTEGER DEFAULT 0,
                        usable_n INTEGER DEFAULT 0,
                        useless_n INTEGER DEFAULT 0,
                        utility_sum REAL DEFAULT 0.0,
                        latency_sum REAL DEFAULT 0.0,
                        total_n INTEGER DEFAULT 0,
                        last_reason TEXT DEFAULT '',
                        updated_ts REAL NOT NULL
                    )
                """)

    def upsert_page(self, page: dict, utility: float, simhash_val: int) -> None:
        url = page.get("url") or ""
        nu = webtools.normalize_url(url)
        if not nu:
            return
        title = (page.get("title") or "")[:240]
        content = (page.get("text") or "")[:12000]
        if len(content) < 120:
            return
        snippet = content[:280].replace("\n", " ")
        offers_json = json.dumps(page.get("offers") or [], ensure_ascii=False)
        dom = page.get("domain") or webtools.domain_of(url)
        now_ts = time.time()
        with self._lock, self._conn() as c:
            with c:
                c.execute("""
                    INSERT INTO pages(url_norm, url, domain, title, date, content, snippet, offers_json, utility, simhash, fetched_ts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url_norm) DO UPDATE SET
                        title=excluded.title, date=excluded.date, content=excluded.content,
                        snippet=excluded.snippet, offers_json=excluded.offers_json,
                        utility=excluded.utility, simhash=excluded.simhash, fetched_ts=excluded.fetched_ts
                """, (nu, url, dom, title, page.get("date") or "", content, snippet, offers_json, float(utility), str(simhash_val), now_ts))
                c.execute("DELETE FROM pages_fts WHERE url_norm = ?", (nu,))
                c.execute("INSERT INTO pages_fts(url_norm, title, content, domain) VALUES (?, ?, ?, ?)", (nu, title, content, dom))

    def record_domain(self, domain: str, verdict: str, utility: float, latency_ms: int = 0, reason: str = "") -> None:
        dom = (domain or "").lower().strip()
        if not dom:
            return
        hv = 1 if verdict == "high_value" else 0
        us = 1 if verdict == "usable" else 0
        ul = 1 if verdict == "useless" else 0
        with self._lock, self._conn() as c:
            with c:
                c.execute("""
                    INSERT INTO domain_rep(domain, high_value_n, usable_n, useless_n, utility_sum, latency_sum, total_n, last_reason, updated_ts)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(domain) DO UPDATE SET
                        high_value_n = high_value_n + ?,
                        usable_n = usable_n + ?,
                        useless_n = useless_n + ?,
                        utility_sum = utility_sum + ?,
                        latency_sum = latency_sum + ?,
                        total_n = total_n + 1,
                        last_reason = CASE WHEN ? != '' THEN ? ELSE last_reason END,
                        updated_ts = ?
                """, (dom, hv, us, ul, float(utility), float(latency_ms), reason[:80], time.time(),
                      hv, us, ul, float(utility), float(latency_ms), reason[:80], reason[:80], time.time()))

    def domain_prior(self, domain: str) -> tuple[float | None, dict | None]:
        """Return Bayesian-smoothed learned utility prior in [0, 1] for a domain, or None if unseen."""
        dom = (domain or "").lower().strip()
        if not dom:
            return None, None
        with self._lock, self._conn() as c:
            row = c.execute("SELECT * FROM domain_rep WHERE domain = ?", (dom,)).fetchone()
        if not row or row["total_n"] <= 0:
            return None, None
        # Smooth with weak prior (2 pseudo-observations at 0.55) so 1 flaky failure doesn't permanently ban a site
        n = row["total_n"]
        smoothed = (row["utility_sum"] + 2.0 * 0.55) / (n + 2.0)
        useless_rate = row["useless_n"] / n
        return round(smoothed, 3), {
            "total": n, "high_value": row["high_value_n"], "useless": row["useless_n"],
            "useless_rate": round(useless_rate, 2), "avg_ms": int(row["latency_sum"] / n),
            "last_reason": row["last_reason"],
        }

    def search_fts(self, query: str, *, limit: int = 6, max_age_s: float = 7 * 86400) -> list[dict]:
        terms = _content_terms(query)[:8]
        entities = _extract_entities(query)
        if not terms:
            return []
        fts_q = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms)
        cutoff = time.time() - max_age_s
        try:
            with self._lock, self._conn() as c:
                rows = c.execute("""
                    SELECT p.url, p.domain, p.title, p.date, p.snippet, p.content, p.offers_json, p.utility, p.fetched_ts,
                           bm25(pages_fts, 3.0, 1.0, 0.5) AS rank_score
                    FROM pages_fts
                    JOIN pages p ON p.url_norm = pages_fts.url_norm
                    WHERE pages_fts MATCH ? AND p.fetched_ts >= ? AND p.utility >= 0.45
                    ORDER BY rank_score ASC
                    LIMIT ?
                """, (fts_q, cutoff, limit * 3)).fetchall()
        except sqlite3.OperationalError:
            return []
        out = []
        need_ents = max(1, math.ceil(len(entities) * 0.45)) if entities else 1
        for r in rows:
            blob = f"{r['title']} {r['content'][:4000]}".lower()
            ent_hits = sum(1 for e in entities if e in blob)
            if entities and ent_hits < need_ents:
                continue  # prevent cross-topic leakage from OR-matched generic words
            offers = []
            try:
                offers = json.loads(r["offers_json"] or "[]")
            except ValueError:
                pass
            out.append({
                "title": r["title"],
                "url": r["url"],
                "domain": r["domain"],
                "date": r["date"],
                "snippet": r["snippet"],
                "cached_text": r["content"],
                "offer": offers[0] if offers else None,
                "local_utility": r["utility"],
                "fetched_ts": r["fetched_ts"],
            })
            if len(out) >= limit:
                break
        return out

    def stats(self) -> dict:
        with self._lock, self._conn() as c:
            p_cnt = c.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
            d_cnt = c.execute("SELECT COUNT(*) FROM domain_rep").fetchone()[0]
            top_good = [dict(r) for r in c.execute(
                "SELECT domain, high_value_n, useless_n, total_n, ROUND(utility_sum / MAX(1, total_n), 2) AS avg_util "
                "FROM domain_rep WHERE total_n >= 1 ORDER BY avg_util DESC, high_value_n DESC LIMIT 8"
            ).fetchall()]
            top_bad = [dict(r) for r in c.execute(
                "SELECT domain, useless_n, total_n, last_reason, ROUND(utility_sum / MAX(1, total_n), 2) AS avg_util "
                "FROM domain_rep WHERE useless_n >= 1 ORDER BY useless_n DESC, avg_util ASC LIMIT 8"
            ).fetchall()]
        return {"indexed_pages": p_cnt, "tracked_domains": d_cnt, "top_trusted": top_good, "top_blocked_or_useless": top_bad}


# ---------------------------------------------------------------- Zero-Key In-House Direct Providers

def _prov_ddg_lite(query: str, n: int) -> list[dict]:
    """DuckDuckGo Lite endpoint — minimal HTML, fast, often works cleanly when full HTML throttles."""
    raw, _, _, _ = _http_get("https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query}), timeout=12)
    page = raw.decode("utf-8", "replace")
    out = []
    links = re.findall(r'<a[^>]+class=["\']result-link["\'][^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', page, re.S | re.I)
    snips = re.findall(r'<td[^>]+class=["\']result-snippet["\'][^>]*>(.*?)</td>', page, re.S | re.I)
    for idx, (href, title) in enumerate(links):
        url = html.unescape(href)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if q.get("uddg"):
            url = q["uddg"][0]
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith("http") or "duckduckgo.com/y.js" in url:
            continue
        sn = webtools._strip(snips[idx]) if idx < len(snips) else ""
        out.append({"title": webtools._strip(title), "url": url, "snippet": sn, "date": ""})
        if len(out) >= n:
            break
    return out


def _prov_yahoo(query: str, n: int) -> list[dict]:
    """Yahoo organic search with RU= redirect unwrapping (independent discovery index)."""
    raw, _, _, _ = _http_get("https://search.yahoo.com/search?" + urllib.parse.urlencode({"p": query, "ei": "UTF-8"}), timeout=12)
    page = raw.decode("utf-8", "replace")
    out = []
    for block in re.split(r'(?=<div[^>]+class="[^"]*\balgo\b)', page)[1:]:
        m = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        url = html.unescape(m.group(1))
        ru = re.search(r"/RU=([^/]+)/R[KT]=", url)
        if ru:
            url = urllib.parse.unquote(ru.group(1))
        if not url.startswith("http") or "yahoo.com/" in webtools.domain_of(url):
            continue
        sn_m = re.search(r'<div[^>]+class="[^"]*compText[^"]*"[^>]*>(.*?)</div>', block, re.S)
        title = webtools._strip(m.group(2))
        if not title or len(title) < 3:
            continue
        out.append({"title": title, "url": url, "snippet": webtools._strip(sn_m.group(1)) if sn_m else "", "date": ""})
        if len(out) >= n:
            break
    return out


def _prov_news_rss(query: str, n: int, gl: str = "") -> list[dict]:
    """Zero-key direct News RSS (Bing News RSS + Google News RSS) — ultra-reliable on cloud IPs with exact dates."""
    out: list[dict] = []
    # Bing News RSS returns direct publisher URLs (wrapped in ?url=... which we unwrap cleanly)
    cc = "en-IN" if gl == "in" else "en-US"
    try:
        raw, _, _, _ = _http_get(
            "https://www.bing.com/news/search?" + urllib.parse.urlencode({"q": query, "format": "rss", "mkt": cc}),
            timeout=11,
        )
        root = ET.fromstring(raw)
        for item in root.findall(".//item"):
            title = webtools._strip(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
            if qs.get("url"):
                link = qs["url"][0]
            desc = webtools._strip(item.findtext("description") or "")
            dt = webtools.fmt_date(item.findtext("pubDate") or "")
            if title and link.startswith("http"):
                out.append({"title": title, "url": link, "snippet": desc[:320], "date": dt})
            if len(out) >= n:
                break
    except Exception:
        pass
    if len(out) < n:
        try:
            ceid = "IN:en" if gl == "in" else "US:en"
            gl_p = "IN" if gl == "in" else "US"
            raw, _, _, _ = _http_get(
                "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query, "hl": "en", "gl": gl_p, "ceid": ceid}),
                timeout=11,
            )
            root = ET.fromstring(raw)
            for item in root.findall(".//item"):
                title = webtools._strip(item.findtext("title") or "")
                link = (item.findtext("link") or "").strip()
                src = item.find("source")
                src_url = src.attrib.get("url", "") if src is not None else ""
                desc = webtools._strip(item.findtext("description") or "")
                dt = webtools.fmt_date(item.findtext("pubDate") or "")
                if title and link.startswith("http"):
                    out.append({"title": title, "url": link, "snippet": (f"{src.text}: " if src is not None and src.text else "") + desc[:280], "date": dt, "publisher_url": src_url})
                if len(out) >= n:
                    break
        except Exception:
            pass
    return out[:n]


def _prov_openalex(query: str, n: int) -> list[dict]:
    """Zero-key OpenAlex scholarly API (250M+ papers, citations, open-access PDFs)."""
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode({
        "search": query, "per-page": min(n, 8), "sort": "relevance_score:desc",
        "select": "id,title,publication_year,publication_date,cited_by_count,primary_location,open_access,abstract_inverted_index",
    })
    raw, _, _, _ = _http_get(url, timeout=12, headers={"User-Agent": "SabhaSearch/1.0 (mailto:research@sabha.local)"})
    out = []
    for w in json.loads(raw).get("results", []):
        title = (w.get("title") or "").strip()
        oa = (w.get("open_access") or {}).get("oa_url") or ""
        loc = (w.get("primary_location") or {}).get("landing_page_url") or ""
        link = oa or loc or (w.get("id") or "")
        if not title or not link:
            continue
        # Reconstruct short abstract from OpenAlex inverted index
        inv = w.get("abstract_inverted_index") or {}
        words_pos = []
        for word, pos_list in inv.items():
            for pos in pos_list:
                if pos < 55:
                    words_pos.append((pos, word))
        words_pos.sort()
        abst = " ".join(x[1] for x in words_pos)
        cites = w.get("cited_by_count") or 0
        sn = f"Cited {cites}× · {abst}" if abst else f"OpenAlex · Cited {cites}×"
        out.append({"title": title, "url": link, "snippet": sn[:340], "date": webtools.fmt_date(w.get("publication_date") or str(w.get("publication_year") or ""))})
    return out[:n]


def _prov_github(query: str, n: int) -> list[dict]:
    """Zero-key GitHub Public Repository Search API (narrowed to 2-3 core tokens for high recall)."""
    core = _content_terms(query)[:3]
    q_gh = " ".join(core) or query[:60]
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({"q": q_gh, "sort": "stars", "per_page": min(n, 8)})
    raw, _, _, _ = _http_get(url, timeout=11, headers={"Accept": "application/vnd.github+json", "User-Agent": "SabhaSearch/1.0"})
    out = []
    for r in json.loads(raw).get("items", []):
        link = r.get("html_url") or ""
        if not link:
            continue
        stars = r.get("stargazers_count") or 0
        lang = r.get("language") or ""
        desc = (r.get("description") or "").strip()
        sn = f"★{stars:,}" + (f" · {lang}" if lang else "") + (f" — {desc}" if desc else "")
        out.append({"title": f"{r.get('full_name', '')} (GitHub)", "url": link, "snippet": sn[:340], "date": webtools.fmt_date(r.get("pushed_at") or r.get("updated_at"))})
    return out[:n]


def _prov_huggingface(query: str, n: int) -> list[dict]:
    """Zero-key Hugging Face Hub Models API for live open-weight AI models."""
    # HF search matches repo/model identifiers, so narrow long natural queries to the primary model token(s)
    ents = _extract_entities(query)
    model_toks = [e for e in ents if re.search(r"[a-z]\d|\d[a-z]|qwen|llama|deepseek|mistral|gemma|phi|jepa|mamba|flux|whisper|bge|jina", e, re.I)]
    q_hf = " ".join((model_toks or ents)[:2]) or query[:40]
    url = "https://huggingface.co/api/models?" + urllib.parse.urlencode({"search": q_hf, "sort": "downloads", "direction": "-1", "limit": min(n, 8)})
    raw, _, _, _ = _http_get(url, timeout=11, headers={"User-Agent": "SabhaSearch/1.0"})
    out = []
    for m in json.loads(raw):
        mid = m.get("id") or m.get("modelId") or ""
        if not mid:
            continue
        dls = m.get("downloads") or 0
        likes = m.get("likes") or 0
        pipe = m.get("pipeline_tag") or ""
        tags = ", ".join((m.get("tags") or [])[:5])
        sn = f"HF Model · {dls:,} downloads · ♥{likes:,}" + (f" · {pipe}" if pipe else "") + (f" · [{tags}]" if tags else "")
        out.append({"title": f"{mid} — Hugging Face", "url": f"https://huggingface.co/{mid}", "snippet": sn[:340], "date": webtools.fmt_date(m.get("lastModified") or m.get("createdAt"))})
    return out[:n]


def _prov_stackexchange(query: str, n: int) -> list[dict]:
    """Zero-key StackOverflow/StackExchange Search API for code & troubleshooting."""
    q_so = " ".join(_content_terms(query)[:5]) or query[:80]
    url = "https://api.stackexchange.com/2.3/search/advanced?" + urllib.parse.urlencode({
        "q": q_so, "order": "desc", "sort": "relevance", "site": "stackoverflow", "pagesize": min(n, 8),
    })
    raw, _, _, _ = _http_get(url, timeout=11, headers={"User-Agent": "SabhaSearch/1.0"})
    out = []
    for it in json.loads(raw).get("items", []):
        link = it.get("link") or ""
        if not link:
            continue
        score = it.get("score") or 0
        ans = it.get("answer_count") or 0
        tags = ", ".join((it.get("tags") or [])[:4])
        dt = time.strftime("%d %b %Y", time.gmtime(float(it.get("last_activity_date") or 0))) if it.get("last_activity_date") else ""
        out.append({
            "title": html.unescape(it.get("title") or ""),
            "url": link,
            "snippet": f"StackOverflow · {score}↑ · {ans} answers · [{tags}]",
            "date": webtools.fmt_date(dt),
        })
    return out[:n]


def _prov_wikipedia(query: str, n: int) -> list[dict]:
    """Zero-key Wikipedia API with Wikimedia-compliant User-Agent so cloud IPs are never 403-blocked."""
    url = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
        {"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": min(n, 8)}
    )
    raw, _, _, _ = _http_get(url, timeout=11, headers={"User-Agent": "SabhaSearch/1.0 (https://github.com/Maverick-Ansh/SabhaForAll)"})
    hits = json.loads(raw).get("query", {}).get("search", [])
    return [{
        "title": h["title"] + " (Wikipedia)",
        "snippet": webtools._strip(h.get("snippet", "")),
        "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(h["title"].replace(" ", "_")),
        "date": webtools.fmt_date(h.get("timestamp")),
    } for h in hits][:n]


def _prov_hn(query: str, n: int) -> list[dict]:
    """Zero-key Algolia Hacker News search narrowed to top 3 core terms for strong recall."""
    q_hn = " ".join(_content_terms(query)[:3]) or query[:60]
    return webtools._hn(q_hn, min(n, 6))


def _prov_arxiv(query: str, n: int) -> list[dict]:
    q_clean = " ".join(_content_terms(query)[:5]) or query
    hits = webtools.papers(q_clean, min(n, 6))
    return [{
        "title": p["title"],
        "url": p["url"],
        "snippet": (p.get("abstract") or "")[:340],
        "date": webtools.fmt_date(p.get("date")),
    } for p in hits]


# ---------------------------------------------------------------- Provider Circuit Breaker

class ProviderHealth:
    """Tracks live provider latency & consecutive failures to skip broken/throttled sources in <1ms."""

    def __init__(self, fail_threshold: int = 3, cooldown_s: float = 90.0):
        self._lock = threading.Lock()
        self.fail_threshold = fail_threshold
        self.cooldown_s = cooldown_s
        self._state: dict[str, dict] = {}

    def allow(self, name: str) -> bool:
        with self._lock:
            st = self._state.get(name)
            if not st:
                return True
            return time.time() >= st.get("cooldown_until", 0.0)

    def record(self, name: str, ok: bool, latency_ms: int, hits: int = 0) -> None:
        with self._lock:
            st = self._state.setdefault(name, {"ok": 0, "fail": 0, "consec_fail": 0, "hits": 0, "ms_sum": 0, "cooldown_until": 0.0})
            st["ms_sum"] += latency_ms
            if ok and hits > 0:
                st["ok"] += 1
                st["hits"] += hits
                st["consec_fail"] = 0
                st["cooldown_until"] = 0.0
            else:
                st["fail"] += 1
                st["consec_fail"] += 1
                if st["consec_fail"] >= self.fail_threshold:
                    st["cooldown_until"] = time.time() + self.cooldown_s

    def snapshot(self) -> dict:
        now_t = time.time()
        with self._lock:
            out = {}
            for k, v in self._state.items():
                tot = max(1, v["ok"] + v["fail"])
                out[k] = {
                    "ok": v["ok"], "fail": v["fail"], "hits": v["hits"],
                    "avg_ms": int(v["ms_sum"] / tot),
                    "circuit_open": now_t < v["cooldown_until"],
                }
            return out


# ---------------------------------------------------------------- Front-Head Decision Model

NEURAL_HEAD_SYSTEM = (
    "You are Sabha's Front-Head Search Decision Model. Given a user query, intent, and candidate search results, "
    "decide which URLs will yield REAL, HIGH-VALUE web content and which are useless (SEO fluff, paywalls, "
    "spam aggregators, off-topic clickbait, login walls, or duplicate mirrors).\n"
    "Reply ONLY with JSON:\n"
    "{\"decisions\": [{\"id\": 1, \"action\": \"fetch|snippet_only|drop\", \"score\": 0.0_to_1.0, \"reason\": \"3-6 words\"}]}\n"
    "Mark at most 8 best candidates as \"fetch\", and aggressively \"drop\" useless or off-topic ones."
)


class DecisionHead:
    """Two-stage Front-Head Decision Model:
      Stage 0: Query intent, freshness & optimal in-house provider routing
      Stage 1: Pre-Fetch candidate utility prediction & spam/paywall/off-topic triage
      Stage 2: Post-Fetch web content utility judge (high_value | usable | useless + reason)
    """

    def __init__(self, index: LocalSearchIndex | None = None):
        self.index = index

    # ---- Stage 0: Query Router

    def route(self, query: str, mode_hint: str = "") -> dict:
        q = " ".join((query or "").split())
        mh = (mode_hint or "").strip().lower()
        if mh == "shopping":
            intent = "shopping"
        elif mh == "news":
            intent = "news_live"
        elif mh == "tech":
            if _TROUBLESHOOT_RX.search(q):
                intent = "troubleshooting"
            elif _PAPER_RX.search(q):
                intent = "research_paper"
            elif _ML_MODEL_RX.search(q):
                intent = "ml_models"
            else:
                intent = "code_docs"
        else:
            if _SHOPPING_RX.search(q):
                intent = "shopping"
            elif _TROUBLESHOOT_RX.search(q):
                intent = "troubleshooting"
            elif _PAPER_RX.search(q):
                intent = "research_paper"
            elif _ML_MODEL_RX.search(q):
                intent = "ml_models"
            elif _CODE_DOCS_RX.search(q):
                intent = "code_docs"
            elif _NEWS_RX.search(q):
                intent = "news_live"
            elif _FACTUAL_RX.search(q):
                intent = "factual_entity"
            else:
                intent = "general_web"

        if intent in ("shopping", "news_live") or re.search(r"\b(today|now|live|price|in\s+stock|breaking|2026)\b", q, re.I):
            freshness = "live"
        elif intent in ("ml_models", "research_paper", "code_docs") or re.search(r"\b(latest|2025|sota|benchmark|new)\b", q, re.I):
            freshness = "recent"
        else:
            freshness = "evergreen"

        # Optimal zero-key provider mix & weights per intent (bing_web + news_rss + direct APIs work reliably on cloud IPs)
        recipes: dict[str, list[tuple[str, float]]] = {
            "shopping": [
                ("bing_web", 1.30), ("news_rss", 1.05), ("ddg_lite", 1.15),
                ("yahoo_web", 0.95), ("reddit", 1.0), ("local_index", 0.85),
            ],
            "research_paper": [
                ("arxiv", 1.45), ("openalex", 1.40), ("bing_web", 1.15),
                ("huggingface", 1.15), ("github", 1.15), ("hn", 0.95), ("local_index", 1.05),
            ],
            "ml_models": [
                ("huggingface", 1.45), ("github", 1.38), ("bing_web", 1.25),
                ("arxiv", 1.25), ("hn", 1.15), ("news_rss", 0.95), ("ddg_lite", 1.0), ("local_index", 1.0),
            ],
            "code_docs": [
                ("github", 1.40), ("stackexchange", 1.35), ("bing_web", 1.25),
                ("ddg_lite", 1.10), ("hn", 0.95), ("local_index", 1.0),
            ],
            "troubleshooting": [
                ("stackexchange", 1.48), ("github", 1.38), ("bing_web", 1.25),
                ("hn", 1.0), ("ddg_lite", 1.05), ("reddit", 1.0), ("local_index", 0.95),
            ],
            "news_live": [
                ("news_rss", 1.45), ("bing_web", 1.25), ("hn", 1.05),
                ("ddg_lite", 1.05), ("reddit", 0.95), ("yahoo_web", 0.90),
            ],
            "factual_entity": [
                ("wikipedia", 1.45), ("bing_web", 1.25), ("openalex", 1.05),
                ("ddg_lite", 1.10), ("local_index", 1.05),
            ],
            "general_web": [
                ("bing_web", 1.30), ("wikipedia", 1.05), ("news_rss", 1.00),
                ("ddg_lite", 1.10), ("hn", 0.95), ("reddit", 0.95), ("local_index", 1.0),
            ],
        }
        return {
            "intent": intent,
            "freshness": freshness,
            "entities": _extract_entities(q),
            "terms": _content_terms(q),
            "providers": recipes[intent],
        }

    # ---- Stage 1: Pre-Fetch Candidate Utility & Spam Classifier

    def score_candidate(self, query: str, route_info: dict, cand: dict) -> dict:
        url = str(cand.get("url") or "").strip()
        dom = (cand.get("domain") or webtools.domain_of(url)).lower()
        title = str(cand.get("title") or "")
        snippet = str(cand.get("snippet") or "")
        intent = route_info["intent"]
        terms = route_info["terms"]
        entities = route_info["entities"]

        reasons: list[str] = []
        # 1) Relevance: weighted BM25 + entity coverage
        rel_title = bm25_score(terms, title, avg_len=14.0)
        rel_snip = bm25_score(terms, snippet, avg_len=45.0)
        blob_low = f"{title} {snippet} {url}".lower()
        ent_cov = sum(1 for e in entities if e in blob_low) / max(1, len(entities))
        rel_score = min(1.0, 0.45 * rel_title + 0.25 * rel_snip + 0.30 * ent_cov)
        if ent_cov >= 0.6:
            reasons.append("strong_entity_match")
        elif ent_cov < 0.2 and len(entities) >= 2:
            reasons.append("weak_entity_overlap")

        # 2) Domain authority + learned in-house reputation
        auth = _HIGH_TRUST_DOMAINS.get(dom)
        if auth is None:
            if dom.endswith((".edu", ".gov", ".ac.uk", ".ac.in", ".org")):
                auth = 0.84
                reasons.append("institutional_domain")
            elif dom.startswith("docs.") or ".readthedocs." in dom:
                auth = 0.88
                reasons.append("official_docs")
            elif dom in _HARD_LOW_VALUE_DOMAINS:
                auth = 0.14
                reasons.append("low_value_or_login_wall_domain")
            elif dom in _PAYWALL_DOMAINS:
                auth = 0.28
                reasons.append("paywall_domain")
            elif dom in _SPAM_OR_WALL_DOMAINS:
                auth = 0.40
                reasons.append("noisy_or_aggregator_domain")
            else:
                auth = 0.58
        else:
            reasons.append("trusted_primary_domain")

        # Learned in-house domain reputation overrides/adjusts static prior!
        if self.index is not None:
            learned, rep_meta = self.index.domain_prior(dom)
            if learned is not None:
                auth = 0.45 * auth + 0.55 * learned
                if rep_meta and rep_meta["useless_rate"] >= 0.65 and rep_meta["total"] >= 2:
                    reasons.append(f"learned_useless_domain({rep_meta['last_reason'] or 'low_yield'})")
                elif rep_meta and learned >= 0.72 and rep_meta["total"] >= 2:
                    reasons.append("learned_high_yield_domain")

        # 3) Intent-Domain alignment bonus/penalty
        intent_adj = 0.0
        if intent in ("research_paper", "ml_models") and any(d in dom for d in ("arxiv.org", "huggingface.co", "github.com", "openreview.net", "openalex.org", "semanticscholar.org")):
            intent_adj += 0.15
            reasons.append("vertical_match")
        elif intent in ("code_docs", "troubleshooting") and any(d in dom for d in ("github.com", "stackoverflow.com", "stackexchange.com", "docs.", "readthedocs", "pypi.org")):
            intent_adj += 0.15
            reasons.append("vertical_match")
        elif intent == "shopping" and cand.get("offer"):
            intent_adj += 0.16
            reasons.append("verified_offer_signal")

        # 4) URL hygiene & spam/SEO-slop signals
        url_pen = 0.0
        if _BAD_URL_PATH_RX.search(url):
            url_pen += 0.22
            reasons.append("listing_or_junk_url")
        if _SEO_SLOP_RX.search(f"{title} {snippet}"):
            url_pen += 0.20
            reasons.append("seo_listicle_signal")
        if "news.google.com/rss/articles/" in url:
            # Google News RSS redirect URLs can't be fetched cleanly without JS redirect — keep snippet_only
            url_pen += 0.12
            reasons.append("rss_redirect_snippet_only")

        # 5) Freshness + cross-engine consensus
        dt = str(cand.get("date") or "")
        fresh_adj = 0.0
        if route_info["freshness"] == "live":
            if any(y in dt for y in ("2026", "2025")):
                fresh_adj += 0.08
            elif re.search(r"\b20(?:1[0-9]|2[0-2])\b", dt):
                fresh_adj -= 0.18
                reasons.append("stale_date")
        engines = cand.get("engines") or []
        consensus = min(0.14, 0.07 * max(0, len(engines) - 1))
        if len(engines) >= 2:
            reasons.append("cross_engine_consensus")

        # Combined utility prediction [0, 1]
        rrf_norm = min(1.0, float(cand.get("score") or 0.0) * 14.0)
        pred = (
            0.36 * rel_score
            + 0.30 * auth
            + 0.14 * rrf_norm
            + 0.10 * (1.0 if len(snippet) >= 60 else 0.4)
            + intent_adj
            + fresh_adj
            + consensus
            - url_pen
        )
        pred = round(max(0.0, min(1.0, pred)), 3)

        # Action decision
        if dom in _HARD_LOW_VALUE_DOMAINS or (ent_cov == 0.0 and len(entities) >= 2 and pred < 0.42) or pred < 0.32:
            action = "drop"
        elif dom in _PAYWALL_DOMAINS or "news.google.com/rss/articles/" in url or pred < 0.48:
            action = "snippet_only"
        else:
            action = "fetch"

        return {
            **cand,
            "utility_pred": pred,
            "pre_action": action,
            "pre_reasons": reasons[:4],
            "entity_coverage": round(ent_cov, 2),
        }

    def triage_candidates(self, query: str, route_info: dict, candidates: list[dict], *, neural_decisions: dict[int, dict] | None = None) -> dict:
        """Rank and partition candidates into `to_fetch`, `snippet_only`, and `dropped`."""
        scored = [self.score_candidate(query, route_info, c) for c in candidates]
        if neural_decisions:
            for idx, c in enumerate(scored, 1):
                nd = neural_decisions.get(idx)
                if not nd:
                    continue
                n_sc = max(0.0, min(1.0, float(nd.get("score", c["utility_pred"]))))
                n_act = str(nd.get("action") or "").lower()
                n_rsn = str(nd.get("reason") or "").strip()[:60]
                c["utility_pred"] = round(0.55 * n_sc + 0.45 * c["utility_pred"], 3)
                if n_act in ("fetch", "snippet_only", "drop"):
                    # Keep hard domain drops dropped, otherwise honor neural head
                    if c["pre_action"] == "drop" and c["domain"] in _HARD_LOW_VALUE_DOMAINS:
                        pass
                    else:
                        c["pre_action"] = n_act
                if n_rsn:
                    c["pre_reasons"] = [f"head:{n_rsn}"] + c["pre_reasons"][:3]

        scored.sort(key=lambda x: (-x["utility_pred"], -(x.get("score") or 0.0)))
        to_fetch = [c for c in scored if c["pre_action"] == "fetch"]
        snippet_only = [c for c in scored if c["pre_action"] == "snippet_only"]
        dropped = [c for c in scored if c["pre_action"] == "drop"]
        # Safety net: if aggressive triage dropped everything, promote top 3 non-hard-spam, non-redirect candidates
        if not to_fetch and (snippet_only or dropped):
            rescue = [
                c for c in (snippet_only + dropped)
                if c["domain"] not in _HARD_LOW_VALUE_DOMAINS and "news.google.com/rss/articles/" not in (c.get("url") or "")
            ][:3]
            for c in rescue:
                c["pre_action"] = "fetch"
                c["pre_reasons"] = c["pre_reasons"] + ["safety_rescue"]
            to_fetch = rescue
            snippet_only = [c for c in snippet_only if c not in rescue]
            dropped = [c for c in dropped if c not in rescue]
        return {"all": scored, "to_fetch": to_fetch, "snippet_only": snippet_only, "dropped": dropped}

    # ---- Stage 2: Post-Fetch Content Utility Judge

    def judge_page(self, query: str, route_info: dict, page: dict, seen_hashes: list[int]) -> dict:
        """Judge whether a fetched webpage is `high_value`, `usable`, or `useless` (with explicit reason)."""
        text = (page.get("text") or "").strip()
        title = (page.get("title") or "").strip()
        offers = page.get("offers") or []
        link_ratio = float(page.get("link_ratio") or 0.0)
        head_sample = f"{title}\n{text[:1800]}"
        entities = route_info["entities"]
        terms = route_info["terms"]

        # 1) Hard useless checks (bot walls & paywalls first so short Cloudflare shells get exact labels)
        if not page.get("ok"):
            return {"verdict": "useless", "utility": 0.05, "reason": page.get("error") or "fetch_failed", "simhash": 0}
        if _BOT_WALL_RX.search(head_sample) and len(text) < 2500:
            return {"verdict": "useless", "utility": 0.04, "reason": "bot_challenge_or_js_wall", "simhash": 0}
        if _PAYWALL_TEXT_RX.search(head_sample) and len(text) < 1800:
            return {"verdict": "useless", "utility": 0.12, "reason": "paywall_or_login_wall", "simhash": 0}
        if len(text) < 140 and not offers:
            return {"verdict": "useless", "utility": 0.05, "reason": "thin_or_empty", "simhash": 0}
        if link_ratio > 0.72 and len(text) < 1500 and not offers:
            return {"verdict": "useless", "utility": 0.15, "reason": "boilerplate_or_nav_slop", "simhash": 0}

        # 2) Near-duplicate detection (64-bit SimHash)
        sh = simhash64(text)
        if sh and any(hamming64(sh, prev) <= 6 for prev in seen_hashes if prev):
            return {"verdict": "useless", "utility": 0.18, "reason": "near_duplicate_content", "simhash": sh}

        # 3) Entity & BM25 topicality in ACTUAL page body (catches clickbait!)
        body_low = (title + " " + text[:8000]).lower()
        ent_cov = sum(1 for e in entities if e in body_low) / max(1, len(entities))
        bm = bm25_score(terms, text[:6000], avg_len=350.0)
        if ent_cov < 0.15 and bm < 0.18 and not offers:
            return {"verdict": "useless", "utility": 0.18, "reason": "off_topic_mismatch", "simhash": sh}

        # 4) Content richness & freshness quality
        length_score = min(1.0, len(text) / 2200.0)
        cleanliness = max(0.0, 1.0 - max(0.0, link_ratio - 0.25) * 1.4)
        slop_pen = 0.22 if _SEO_SLOP_RX.search(text[:3000]) else 0.0
        dt = str(page.get("date") or "")
        stale_pen = 0.0
        if route_info["freshness"] == "live" and re.search(r"\b20(?:1[0-9]|2[0-1])\b", dt) and not re.search(r"\b202[5-6]\b", text[:3000]):
            stale_pen = 0.28
        concrete_bonus = 0.12 if (offers or re.search(r"(?:₹|\$|€|£|\d+\.\d+%|\b(?:accuracy|f1|bleu|mmlu|fid|latency|tokens/s)\b)", text[:4000], re.I)) else 0.0

        utility = round(max(0.0, min(1.0,
            0.34 * bm + 0.28 * ent_cov + 0.20 * length_score + 0.18 * cleanliness + concrete_bonus - slop_pen - stale_pen
        )), 3)

        if utility < 0.34:
            reason = "stale_for_live_query" if stale_pen > 0 else ("seo_slop_low_density" if slop_pen > 0 else "low_information_density")
            return {"verdict": "useless", "utility": utility, "reason": reason, "simhash": sh}

        verdict = "high_value" if utility >= 0.62 else "usable"
        reason = "dense_verified_evidence" if verdict == "high_value" else "relevant_usable_source"
        return {
            "verdict": verdict, "utility": utility, "reason": reason, "simhash": sh,
            "signals": {"bm25": round(bm, 2), "entity_coverage": round(ent_cov, 2), "cleanliness": round(cleanliness, 2), "chars": len(text)},
        }


# ---------------------------------------------------------------- Unified In-House Search Engine

class SabhaSearchEngine:
    """Complete in-house zero-key SOTA search engine orchestrating:
      Route -> Multi-Provider RRF Discovery -> Pre-Fetch Decision Head ->
      Parallel In-House Fetch & Hydration -> Post-Fetch Content Utility Judge ->
      Adaptive Backfill -> BM25 Passage Slicing -> Persistent Local FTS5 Indexing.
    """

    def __init__(self, data_dir: str | Path | None = None):
        base = Path(data_dir) if data_dir else Path(webtools.CACHE_DIR)
        self.index = LocalSearchIndex(base / "search_index.sqlite")
        self.health = ProviderHealth()
        self.head = DecisionHead(self.index)

    def _run_provider(self, name: str, query: str, per_engine: int, gl: str, freshness: str) -> list[dict]:
        if name != "local_index" and not self.health.allow(name):
            return []
        t0 = time.time()
        try:
            if name == "local_index":
                if freshness == "live":
                    return []  # never serve stale cached pages for live shopping/breaking-news queries
                ttl = 7 * 86400.0 if freshness == "recent" else 30 * 86400.0
                return self.index.search_fts(query, limit=per_engine, max_age_s=ttl)
            if name == "ddg_lite":
                hits = _prov_ddg_lite(query, per_engine)
            elif name == "ddg_html":
                hits = webtools._ddg(query, per_engine)
            elif name == "bing_web":
                hits = webtools._bing(query, per_engine)
            elif name == "yahoo_web":
                hits = _prov_yahoo(query, per_engine)
            elif name == "news_rss":
                hits = _prov_news_rss(query, per_engine, gl=gl)
            elif name == "arxiv":
                hits = _prov_arxiv(query, per_engine)
            elif name == "openalex":
                hits = _prov_openalex(query, per_engine)
            elif name == "github":
                hits = _prov_github(query, per_engine)
            elif name == "huggingface":
                hits = _prov_huggingface(query, per_engine)
            elif name == "stackexchange":
                hits = _prov_stackexchange(query, per_engine)
            elif name == "wikipedia":
                hits = _prov_wikipedia(query, per_engine)
            elif name == "reddit":
                hits = webtools._reddit(query, min(per_engine, 6))
            elif name == "hn":
                hits = _prov_hn(query, min(per_engine, 6))
            else:
                hits = []
            ms = int((time.time() - t0) * 1000)
            self.health.record(name, True, ms, len(hits))
            return hits
        except Exception:
            ms = int((time.time() - t0) * 1000)
            self.health.record(name, False, ms, 0)
            return []

    def discover(
        self,
        queries: list[str],
        *,
        mode_hint: str = "",
        max_results: int = 20,
        per_engine: int = 6,
        max_per_domain: int = 2,
        gl: str = "",
    ) -> dict:
        """Stage 0 + Multi-Provider Parallel Discovery + RRF Fusion (100% zero-key in-house)."""
        clean_qs = [q.strip()[:160] for q in queries if str(q or "").strip()][:6]
        if not clean_qs:
            return {"route": self.head.route("", mode_hint), "results": [], "offers": [], "engines": [], "queries": []}

        route = self.head.route(clean_qs[0], mode_hint)
        providers = route["providers"]
        freshness = route["freshness"]

        # Optional keyed bonus if user already set one (never required)
        keyed = webtools.active_keyed_engines()
        serper_key = os.environ.get("SERPER_API_KEY", "").strip()

        tasks: list[tuple[str, str, float, object]] = []
        for qi, q in enumerate(clean_qs):
            if serper_key and route["intent"] == "shopping" and qi < 2:
                tasks.append(("serper_shopping", q, 1.45, lambda _q=q: webtools._serper_shopping(_q, per_engine, serper_key, gl=gl)))
            for kname, kkey, kfn in keyed[:1]:
                tasks.append((kname, q, 1.30, lambda _q=q, _k=kkey, _fn=kfn: _fn(_q, per_engine, _k)))
            for pname, weight in providers:
                # Fan out primary discovery across queries; verticals run on first 2 queries
                if pname in ("local_index", "wikipedia", "reddit", "hn", "huggingface", "stackexchange", "openalex") and qi >= 2:
                    continue
                if pname in ("yahoo_web", "news_rss") and qi >= 3:
                    continue
                tasks.append((pname, q, weight, lambda _p=pname, _q=q: self._run_provider(_p, _q, per_engine, gl, freshness)))
            # Keep ddg_html as secondary backup if ddg_lite is in circuit cooldown
            if qi < 2 and not self.health.allow("ddg_lite"):
                tasks.append(("ddg_html", q, 1.05, lambda _q=q: self._run_provider("ddg_html", _q, per_engine, gl, freshness)))

        fused: dict[str, dict] = {}
        engines_ok: set[str] = set()
        direct_offers: list[dict] = []

        with ThreadPoolExecutor(max_workers=min(14, max(1, len(tasks)))) as ex:
            futs = {ex.submit(fn): (ename, weight) for ename, _q, weight, fn in tasks}
            for fut in as_completed(futs):
                ename, weight = futs[fut]
                try:
                    hits = fut.result() or []
                except Exception:
                    continue
                if hits:
                    engines_ok.add(ename)
                for rank, h in enumerate(hits, start=1):
                    url = str(h.get("url") or "").strip()
                    if not url:
                        continue
                    if h.get("offer"):
                        direct_offers.append(h["offer"])
                    key = webtools.normalize_url(url)
                    rrf = weight / (18.0 + rank)
                    if h.get("date") and any(y in str(h["date"]) for y in ("2025", "2026")):
                        rrf *= 1.12
                    rec = fused.get(key)
                    if rec is None:
                        fused[key] = {
                            "title": h.get("title") or "",
                            "url": url,
                            "domain": webtools.domain_of(url),
                            "snippet": h.get("snippet") or "",
                            "date": h.get("date") or "",
                            "offer": h.get("offer"),
                            "cached_text": h.get("cached_text") or "",
                            "engines": [ename],
                            "score": rrf,
                        }
                    else:
                        rec["score"] += rrf
                        if ename not in rec["engines"]:
                            rec["engines"].append(ename)
                        if len(h.get("snippet") or "") > len(rec["snippet"]):
                            rec["snippet"] = h["snippet"]
                        if not rec["date"] and h.get("date"):
                            rec["date"] = h["date"]
                        if not rec.get("offer") and h.get("offer"):
                            rec["offer"] = h["offer"]
                        if not rec.get("cached_text") and h.get("cached_text"):
                            rec["cached_text"] = h["cached_text"]

        ranked = sorted(fused.values(), key=lambda x: -x["score"])
        diverse, dom_cnt = [], {}
        for r in ranked:
            dom = r["domain"] or r["url"]
            if dom_cnt.get(dom, 0) >= max_per_domain:
                continue
            dom_cnt[dom] = dom_cnt.get(dom, 0) + 1
            diverse.append(r)
            if len(diverse) >= max_results:
                break

        direct_offers.sort(key=lambda o: (o.get("price") is None, o.get("price") or 1e18))
        return {
            "route": route,
            "results": diverse,
            "offers": direct_offers[:12],
            "engines": sorted(engines_ok),
            "queries": clean_qs,
        }

    def fetch_and_judge_with_backfill(
        self,
        query: str,
        route: dict,
        to_fetch: list[dict],
        *,
        target_good: int = 6,
        max_fetch_total: int = 11,
        max_chars: int = 10000,
    ) -> dict:
        """Fetch top triaged URLs in parallel, run Stage-2 Utility Judge, and auto-backfill if pages are useless."""
        kept: list[dict] = []
        rejected: list[dict] = []
        seen_hashes: list[int] = []
        idx = 0
        fetched_total = 0

        while idx < len(to_fetch) and len(kept) < target_good and fetched_total < max_fetch_total:
            need = min(target_good - len(kept) + 2, max_fetch_total - fetched_total, len(to_fetch) - idx)
            batch = to_fetch[idx:idx + need]
            idx += len(batch)
            fetched_total += len(batch)

            # Reuse fresh local_index cached text if available and not a live shopping/news query
            to_net = []
            pages_map: dict[str, dict] = {}
            for c in batch:
                if c.get("cached_text") and route["freshness"] != "live":
                    pages_map[c["url"]] = {
                        "url": c["url"], "final_url": c["url"], "domain": c["domain"],
                        "title": c["title"], "date": c.get("date") or "",
                        "text": c["cached_text"][:max_chars],
                        "offers": [c["offer"]] if c.get("offer") else [],
                        "link_ratio": 0.05, "via": "local_index", "status": 200, "latency_ms": 2, "ok": True,
                    }
                else:
                    to_net.append(c)

            if to_net:
                with ThreadPoolExecutor(max_workers=min(8, len(to_net))) as ex:
                    futs = {ex.submit(fetch_and_extract, c["url"], max_chars=max_chars): c for c in to_net}
                    for fut in as_completed(futs):
                        c = futs[fut]
                        try:
                            pages_map[c["url"]] = fut.result()
                        except Exception as e:
                            pages_map[c["url"]] = {
                                "url": c["url"], "domain": c["domain"], "title": c.get("title") or "",
                                "date": "", "text": "", "offers": [], "link_ratio": 0.0,
                                "via": "error", "error": str(e)[:100], "latency_ms": 0, "ok": False,
                            }

            for c in batch:
                pg = pages_map.get(c["url"]) or {}
                verdict = self.head.judge_page(query, route, pg, seen_hashes)
                self.index.record_domain(
                    c["domain"], verdict["verdict"], verdict["utility"],
                    latency_ms=int(pg.get("latency_ms") or 0),
                    reason="" if verdict["verdict"] != "useless" else verdict["reason"],
                )
                if verdict["verdict"] == "useless":
                    rejected.append({
                        "url": c["url"], "domain": c["domain"], "title": pg.get("title") or c.get("title") or c["domain"],
                        "stage": "post_fetch", "utility": verdict["utility"], "reason": verdict["reason"],
                    })
                else:
                    if verdict.get("simhash"):
                        seen_hashes.append(verdict["simhash"])
                    best_excerpt = extract_best_passages(query, pg.get("text") or "", max_chars=1700)
                    pg_enriched = {
                        **pg,
                        "title": pg.get("title") or c.get("title") or c["domain"],
                        "date": pg.get("date") or c.get("date") or "",
                        "engines": c.get("engines") or [],
                        "snippet": c.get("snippet") or "",
                        "utility": verdict["utility"],
                        "verdict": verdict["verdict"],
                        "judge_reason": verdict["reason"],
                        "signals": verdict.get("signals") or {},
                        "pre_reasons": c.get("pre_reasons") or [],
                        "best_excerpt": best_excerpt,
                    }
                    kept.append(pg_enriched)
                    # Index high-value & usable pages into Sabha's persistent local FTS5 engine!
                    if pg.get("via") != "local_index":
                        try:
                            self.index.upsert_page(pg_enriched, verdict["utility"], verdict.get("simhash") or 0)
                        except Exception:
                            pass

        kept.sort(key=lambda x: -float(x.get("utility") or 0.0))
        return {"kept": kept, "rejected": rejected, "fetched_total": fetched_total}

    def status(self) -> dict:
        return {
            "engine": "sabha-inhouse-v1",
            "zero_key": True,
            "providers": self.health.snapshot(),
            "index": self.index.stats(),
        }


# Process-wide default engine instance (overridden by hub.search_engine with hub's data_dir)
_DEFAULT_ENGINE: SabhaSearchEngine | None = None
_DEFAULT_LOCK = threading.Lock()


def default_engine(data_dir: str | Path | None = None) -> SabhaSearchEngine:
    global _DEFAULT_ENGINE
    with _DEFAULT_LOCK:
        if _DEFAULT_ENGINE is None or (data_dir and Path(data_dir) / "search_index.sqlite" != _DEFAULT_ENGINE.index.path):
            _DEFAULT_ENGINE = SabhaSearchEngine(data_dir=data_dir)
        return _DEFAULT_ENGINE
