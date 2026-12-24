"""Production-grade Persistent Investigation State Machine for Sabha.

Solves the fundamental failure modes of naive persistent agent loops:
  1. Externalized World Memory (Evidence Ledger + Entity Graph + Visited Registry)
     instead of lossy rolling chat history or destructive 220-char truncation.
  2. Priority Search Frontier Queue seeded with orthogonal search axes and
     dynamically expanded from newly discovered URLs, handles, repos, and entities.
  3. Novelty & Information-Gain Gate: measures n-gram Jaccard overlap between turns
     and counts net-new verified sources/entities per round to detect prose death spirals.
  4. Autonomous Frontier Rescue & Goal-Drift Anchoring: when an LLM stalls in prose
     repetition, the harness can pop the highest-value unexplored Frontier action directly
     and feed grounded new evidence back into the loop; when the Frontier is truly
     exhausted across multiple sweeps, it transitions cleanly to saturation synthesis.
  5. Living Cited Deliverable: writes `PERSISTENT_DOSSIER.md` + `persistent_state.json`
     incrementally after every evidence update so stopping at any second yields a
     production-grade cited report.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from . import webtools

_WORD_RX = re.compile(r"[a-z0-9][a-z0-9._-]{1,}", re.I)
_URL_RX = re.compile(r"https?://[^\s<>\"')\]`]+", re.I)
_GH_USER_RX = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)(?:/([A-Za-z0-9._-]+))?", re.I)
_SOCIAL_HANDLE_RX = re.compile(
    r"https?://(?:www\.)?(?:linkedin\.com/in|instagram\.com|x\.com|twitter\.com|kaggle\.com|devpost\.com|medium\.com/@?)([A-Za-z0-9._-]+)",
    re.I,
)
_EMAIL_RX = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_PERSON_PREFIX_RX = re.compile(
    r"^\s*(?:find|who\s+is|search(?:\s+for)?|look\s*up|investigate|profile(?:\s+of)?|background\s+(?:on|of)|info\s+(?:on|about))\s+(.+)$",
    re.I,
)
_TECH_WORDS_RX = re.compile(
    r"\b(arxiv|paper|benchmark|github|repo|model|llm|vlm|cuda|pytorch|python|rust|code|api|sdk|library|"
    r"framework|algorithm|theorem|proof|kernel|compiler|database|docker|kubernetes|price|buy|deal|compare|"
    r"stock|weather|news|error|exception|bug|fix|install|deploy|train|fine-?tune|eval|dataset|architecture)\b",
    re.I,
)
_GH_RESERVED = frozenset({
    "topics", "explore", "search", "trending", "features", "pricing", "orgs", "settings",
    "login", "signup", "sponsors", "about", "marketplace", "pulls", "issues", "notifications",
    "collections", "events", "readme", "security", "enterprise", "team", "site", "apps",
})

# Headless sandbox command traps that always fail or block until timeout
_BLOCKING_GUI_RX = re.compile(r"(?:^|[;&|]\s*)(?:xdg-open|open|firefox|google-chrome|chromium|safari)\b", re.I)
_BLOCKING_DEVSERVER_RX = re.compile(
    r"(?:^|[;&|]\s*)(?:npm\s+run\s+(?:dev|start|serve)|yarn\s+(?:dev|start)|pnpm\s+(?:dev|start)|"
    r"npx\s+vite|vite\b|next\s+dev|flask\s+run|uvicorn\b|python3?\s+-m\s+http\.server)\b",
    re.I,
)


def norm_query(q: str) -> str:
    return " ".join(re.sub(r"[\"'`]+", "", (q or "").lower()).split())


def norm_cmd(cmd: str) -> str:
    return " ".join((cmd or "").strip().split())


def text_shingles(text: str, k: int = 3) -> set[str]:
    words = _WORD_RX.findall((text or "").lower())
    if len(words) < k:
        return set(words)
    return {" ".join(words[i : i + k]) for i in range(len(words) - k + 1)}


def text_similarity(a: str, b: str) -> float:
    """3-gram Jaccard similarity in [0, 1] for catching prose copy-paste loops."""
    sa, sb = text_shingles(a), text_shingles(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return round(inter / float(union), 3) if union else 0.0


def detect_person_subject(goal: str) -> str:
    """If the goal looks like finding/investigating a specific person, return their clean name, else ''."""
    g = " ".join((goal or "").strip().split())
    if not g or len(g) > 90 or _TECH_WORDS_RX.search(g):
        return ""
    m = _PERSON_PREFIX_RX.match(g)
    cand = m.group(1).strip(" ?!.,;:\"'") if m else g.strip(" ?!.,;:\"'")
    # Remove trailing generic words like "online", "profiles", "linkedin"
    cand = re.sub(r"\s+(?:online|profiles?|social\s+media|linkedin|github|details?|info|information)$", "", cand, flags=re.I).strip()
    parts = [p for p in re.findall(r"[A-Za-z][A-Za-z'.-]{1,}", cand)]
    if 2 <= len(parts) <= 4 and all(len(p) >= 2 for p in parts):
        # Reject obvious non-person phrases
        non_person = {"how", "what", "why", "when", "where", "best", "top", "latest", "new", "make", "build", "write", "create"}
        if parts[0].lower() not in non_person:
            return " ".join(p.title() if p.islower() else p for p in parts)
    return ""


def check_headless_command_trap(cmd: str) -> str | None:
    """Detect GUI launchers or unbounded dev servers that waste 120s timeouts in headless sandboxes."""
    c = (cmd or "").strip()
    if not c:
        return None
    if _BLOCKING_GUI_RX.search(c):
        return (
            "[HEADLESS SANDBOX GUARD] GUI browser commands (`xdg-open`, `open`, `firefox`, etc.) cannot open "
            "windows in this headless container. Use `webread \"<url>\"` or `curl -sL --max-time 15` instead."
        )
    if _BLOCKING_DEVSERVER_RX.search(c) and "timeout " not in c and not re.search(r"(?<![&>])&\s*(?:$|;)", c):
        return (
            "[HEADLESS SANDBOX GUARD] Foreground dev servers (`npm run dev`, `vite`, `uvicorn`, etc.) block until "
            "timeout. Wrap with `timeout 10 ...` or inspect files statically without starting a blocking server."
        )
    return None


@dataclass
class FrontierItem:
    kind: str  # "websearch" | "webread" | "papers"
    target: str
    reason: str
    priority: float = 0.7
    axis: str = "general"

    def key(self) -> tuple[str, str]:
        if self.kind == "webread":
            return ("webread", webtools.normalize_url(self.target))
        return (self.kind, norm_query(self.target))

    def as_bash(self) -> str:
        safe = self.target.replace('"', '\\"')
        return f'{self.kind} "{safe}"'

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "target": self.target,
            "reason": self.reason,
            "priority": round(self.priority, 2),
            "axis": self.axis,
        }


@dataclass
class PersistentLedger:
    """Structured persistent world state shared across BattleField, Web Scout, and Talk."""

    goal: str
    work_dir: Path | None = None
    mode: str = "general"
    started_ts: float = field(default_factory=time.time)

    person_subject: str = ""
    goal_terms: list[str] = field(default_factory=list)
    goal_entities: list[str] = field(default_factory=list)

    # Deduplicated registries
    visited_queries: set[str] = field(default_factory=set)
    visited_urls: set[str] = field(default_factory=set)
    visited_cmds: set[str] = field(default_factory=set)
    queued_keys: set[tuple[str, str]] = field(default_factory=set)

    # Priority search frontier
    frontier: list[FrontierItem] = field(default_factory=list)

    # Evidence ledger
    sources: dict[str, dict] = field(default_factory=dict)  # norm_url -> {url, title, domain, snippet, utility, via, discovered_round}
    entities: dict[str, dict] = field(default_factory=dict)  # handle/entity_id -> {label, kind, url, notes, evidence_urls}
    findings: list[dict] = field(default_factory=list)  # [{round, summary, urls}]
    rejected: list[dict] = field(default_factory=list)  # [{target, reason}]

    # Novelty & info-gain tracking
    round_num: int = 0
    recent_assistant_texts: list[str] = field(default_factory=list)
    consec_no_tool_turns: int = 0
    consec_duplicate_turns: int = 0
    consec_zero_gain_rounds: int = 0
    round_history: list[dict] = field(default_factory=list)
    _last_round_source_count: int = 0
    _last_round_entity_count: int = 0

    def __post_init__(self) -> None:
        self.goal = " ".join((self.goal or "").split())
        self.person_subject = detect_person_subject(self.goal)
        self.goal_terms = webtools.keywords(self.goal, 10)
        self.goal_entities = [w.lower() for w in re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]{2,}", self.person_subject or self.goal)][:8]
        if self.person_subject and self.mode == "general":
            self.mode = "person"
        self._seed_initial_frontier()

    # ------------------------------------------------------------ Frontier seeding & management

    def _seed_initial_frontier(self) -> None:
        if self.person_subject:
            name = self.person_subject
            compact = re.sub(r"[^a-z0-9]", "", name.lower())
            seeds = [
                ("websearch", f'"{name}" github OR portfolio OR developer', "Code & GitHub presence", 0.96, "code"),
                ("websearch", f'"{name}" linkedin', "Professional profile & career history", 0.95, "professional"),
                ("websearch", f'"{name}" university OR college OR student OR IIT OR NIT OR Delhi', "Academic affiliation & education", 0.88, "academic"),
                ("websearch", f'"{name}" google scholar OR arxiv OR researchgate OR orcid', "Publications & research footprint", 0.86, "publications"),
                ("websearch", f'"{name}" devpost OR kaggle OR medium OR substack OR hackathon', "Projects, competitions & articles", 0.84, "projects"),
                ("websearch", f'"{name}" x.com OR twitter OR instagram OR youtube', "Public social profiles & bios", 0.80, "social"),
                ("websearch", f'{compact} github', "Exact handle lookup on GitHub", 0.78, "handles"),
            ]
        elif self.mode == "shopping":
            base = " ".join(self.goal_terms[:7]) or self.goal[:80]
            seeds = [
                ("websearch", f"{base} best price deal in stock", "Primary live merchant prices", 0.95, "merchants"),
                ("websearch", f"{base} official store specifications variants", "Official specs & variants", 0.88, "official"),
                ("websearch", f"{base} reddit review pros cons issues", "Real buyer feedback & defects", 0.84, "reviews"),
                ("websearch", f"{base} price history lowest discount", "Historical price floor check", 0.78, "history"),
            ]
        elif self.mode in ("tech", "research_paper", "ml_models"):
            base = " ".join(self.goal_terms[:7]) or self.goal[:80]
            seeds = [
                ("papers", base, "Primary arXiv papers & preprints", 0.95, "papers"),
                ("websearch", f"{base} github official implementation", "Codebases & open-source repos", 0.92, "code"),
                ("websearch", f"{base} benchmark evaluation comparison 2025 2026", "Quantitative benchmarks", 0.90, "benchmarks"),
                ("websearch", f"{base} limitations failure modes critique", "Failure modes & counter-evidence", 0.84, "critique"),
                ("websearch", f"{base} production deployment latency memory", "Real-world engineering constraints", 0.80, "systems"),
            ]
        else:
            base = " ".join(self.goal_terms[:8]) or self.goal[:90]
            seeds = [
                ("websearch", self.goal[:120], "Direct primary overview", 0.95, "primary"),
                ("websearch", f"{base} official primary source 2025 2026", "Authoritative & fresh updates", 0.88, "fresh"),
                ("websearch", f"{base} analysis data evidence", "Deep quantitative analysis", 0.84, "analysis"),
                ("websearch", f"{base} criticism counterarguments edge cases", "Adversarial / counter-evidence check", 0.80, "critique"),
            ]
        for kind, target, reason, prio, axis in seeds:
            self.enqueue(kind, target, reason, priority=prio, axis=axis)

    def enqueue(self, kind: str, target: str, reason: str, *, priority: float = 0.7, axis: str = "discovered") -> bool:
        target = (target or "").strip()
        if not target:
            return False
        item = FrontierItem(kind=kind, target=target, reason=reason[:120], priority=priority, axis=axis)
        k = item.key()
        if kind == "webread" and k[1] in self.visited_urls:
            return False
        if kind in ("websearch", "papers") and k[1] in self.visited_queries:
            return False
        if k in self.queued_keys:
            return False
        self.queued_keys.add(k)
        self.frontier.append(item)
        self.frontier.sort(key=lambda x: -x.priority)
        if len(self.frontier) > 48:
            dropped = self.frontier.pop()
            self.queued_keys.discard(dropped.key())
        return True

    def pop_frontier(self, n: int = 1) -> list[FrontierItem]:
        out: list[FrontierItem] = []
        while self.frontier and len(out) < n:
            it = self.frontier.pop(0)
            k = it.key()
            self.queued_keys.discard(k)
            if it.kind == "webread" and k[1] in self.visited_urls:
                continue
            if it.kind in ("websearch", "papers") and k[1] in self.visited_queries:
                continue
            out.append(it)
        return out

    def peek_frontier(self, n: int = 4) -> list[FrontierItem]:
        valid = []
        for it in self.frontier:
            k = it.key()
            if it.kind == "webread" and k[1] in self.visited_urls:
                continue
            if it.kind in ("websearch", "papers") and k[1] in self.visited_queries:
                continue
            valid.append(it)
            if len(valid) >= n:
                break
        return valid

    # ------------------------------------------------------------ Recording actions & harvesting leads

    def is_duplicate_query(self, kind: str, query: str) -> bool:
        if kind == "webread":
            return webtools.normalize_url(query) in self.visited_urls
        return norm_query(query) in self.visited_queries

    def is_duplicate_cmd(self, cmd: str) -> bool:
        nc = norm_cmd(cmd)
        return nc in self.visited_cmds

    def mark_cmd(self, cmd: str, *, ok: bool = True) -> None:
        if ok:
            self.visited_cmds.add(norm_cmd(cmd))

    def ingest_search_results(self, kind: str, query: str, sources: list[dict], *, round_num: int | None = None) -> dict:
        """Record a search call, store unique verified sources, and harvest high-value follow-up leads."""
        rn = self.round_num if round_num is None else round_num
        nq = norm_query(query)
        self.visited_queries.add(nq)
        new_sources = 0
        new_entities = 0
        new_leads = 0

        for s in sources or []:
            url = str(s.get("url") or "").strip()
            if not url:
                continue
            nu = webtools.normalize_url(url)
            dom = (s.get("domain") or webtools.domain_of(url)).lower()
            title = str(s.get("title") or "").strip()[:160]
            snip = str(s.get("snippet") or s.get("excerpt") or "").strip()[:360]
            util = float(s.get("utility") or s.get("score") or 0.7)

            # Person-lookup false-positive guard (e.g. Jahnvi Kapoor when searching Jahnvi Srivastava)
            if self.person_subject and not self._matches_person_surname(f"{title} {snip} {url}"):
                self.rejected.append({"target": url, "reason": f"name_collision_not_{self.person_subject}"})
                continue

            if nu not in self.sources:
                self.sources[nu] = {
                    "url": url,
                    "title": title or dom,
                    "domain": dom,
                    "snippet": snip,
                    "utility": round(util, 2),
                    "via": s.get("via") or kind,
                    "discovered_round": rn,
                }
                new_sources += 1

            # Harvest primary-profile / repo URLs into Frontier for deep reading & entity tracking
            e_added, l_added = self._harvest_from_url_and_text(url, f"{title} {snip}")
            new_entities += e_added
            new_leads += l_added

        return {"new_sources": new_sources, "new_entities": new_entities, "new_leads": new_leads}

    def ingest_page_read(self, url: str, title: str, text: str, *, round_num: int | None = None) -> dict:
        """Record a fetched page, mark URL visited, and mine cross-links / bios / handles into Frontier."""
        rn = self.round_num if round_num is None else round_num
        nu = webtools.normalize_url(url)
        self.visited_urls.add(nu)
        dom = webtools.domain_of(url).lower()
        new_sources = 0
        snippet = " ".join((text or "").split())[:380]
        if nu not in self.sources:
            self.sources[nu] = {
                "url": url,
                "title": (title or dom)[:160],
                "domain": dom,
                "snippet": snippet,
                "utility": 0.92,
                "via": "webread",
                "discovered_round": rn,
                "read": True,
            }
            new_sources = 1
        else:
            self.sources[nu]["read"] = True
            if title:
                self.sources[nu]["title"] = title[:160]
            if len(snippet) > len(self.sources[nu].get("snippet") or ""):
                self.sources[nu]["snippet"] = snippet

        e_added, l_added = self._harvest_from_url_and_text(url, f"{title}\n{text[:5000]}")
        return {"new_sources": new_sources, "new_entities": e_added, "new_leads": l_added}

    def _matches_person_surname(self, blob: str) -> bool:
        """For person lookups, require the surname (or compact handle) to appear so celebrities with the same first name don't pollute."""
        if not self.person_subject:
            return True
        parts = [p.lower() for p in re.findall(r"[A-Za-z]{2,}", self.person_subject)]
        if len(parts) < 2:
            return True
        lo = (blob or "").lower()
        surname = parts[-1]
        compact = "".join(parts)
        return (surname in lo) or (compact in lo)

    def _harvest_from_url_and_text(self, source_url: str, blob: str) -> tuple[int, int]:
        e_added = 0
        l_added = 0

        # 1. GitHub user & repo discovery
        for m in _GH_USER_RX.finditer(f"{source_url} {blob}"):
            user = m.group(1)
            repo = m.group(2)
            if not user or user.lower() in _GH_RESERVED:
                continue
            if self.person_subject and not self._matches_person_surname(f"{user} {repo or ''} {blob[:400]}"):
                continue
            prof_url = f"https://github.com/{user}"
            ekey = f"github:{user.lower()}"
            if ekey not in self.entities:
                self.entities[ekey] = {
                    "label": f"GitHub @{user}",
                    "kind": "github_profile",
                    "url": prof_url,
                    "notes": f"Discovered via {webtools.domain_of(source_url)}",
                    "evidence_urls": [source_url],
                }
                e_added += 1
            elif source_url not in self.entities[ekey]["evidence_urls"]:
                self.entities[ekey]["evidence_urls"].append(source_url)
            if self.enqueue("webread", prof_url, f"Inspect GitHub profile, bio, repos & links for @{user}", priority=0.94, axis="profile_verify"):
                l_added += 1
            if repo and repo.lower() not in ("blob", "tree", "issues", "pulls", "stargazers", "followers", "following", "repositories", "tab"):
                repo_url = f"https://github.com/{user}/{repo}"
                if self.enqueue("webread", repo_url, f"Read README & metadata for {user}/{repo}", priority=0.82, axis="repo_verify"):
                    l_added += 1

        # 2. Cross-platform social / portfolio handles
        for m in _SOCIAL_HANDLE_RX.finditer(f"{source_url} {blob}"):
            full_u = m.group(0)
            handle = m.group(1).strip("/")
            if not handle or len(handle) < 2:
                continue
            dom = webtools.domain_of(full_u)
            ekey = f"{dom}:{handle.lower()}"
            if ekey not in self.entities:
                self.entities[ekey] = {
                    "label": f"{dom} @{handle}",
                    "kind": "social_profile",
                    "url": full_u,
                    "notes": f"Cross-referenced from {webtools.domain_of(source_url)}",
                    "evidence_urls": [source_url],
                }
                e_added += 1
                if self.person_subject and handle.lower() not in norm_query(self.person_subject):
                    if self.enqueue("websearch", f'"{handle}" "{self.person_subject}"', f"Cross-corroborate handle @{handle} with {self.person_subject}", priority=0.87, axis="corroborate"):
                        l_added += 1

        # 3. Any high-value discovered external links (personal blogs, portfolios, arXiv, HF)
        for u in _URL_RX.findall(blob or "")[:12]:
            u = u.rstrip(".,;:)")
            dom = webtools.domain_of(u).lower()
            if not dom or any(bad in dom for bad in ("google.com", "gstatic.", "schema.org", "w3.org", "shields.io", "githubusercontent.com", "facebook.com", "linkedin.com", "instagram.com")):
                continue
            if any(good in dom for good in ("arxiv.org", "huggingface.co", "devpost.com", "kaggle.com", "orcid.org", "medium.com", "substack.com", "vercel.app", "netlify.app", "github.io")):
                if self.enqueue("webread", u, f"Follow discovered primary link on {dom}", priority=0.85, axis="cross_link"):
                    l_added += 1

        # 4. Emails (recorded as attribution signals, never spammed)
        for em in _EMAIL_RX.findall(blob or "")[:3]:
            if any(skip in em.lower() for skip in ("noreply", "example.com", "support@", "info@")):
                continue
            ekey = f"email:{em.lower()}"
            if ekey not in self.entities:
                self.entities[ekey] = {
                    "label": f"Public contact ({em})",
                    "kind": "contact",
                    "url": source_url,
                    "notes": "Publicly listed on source page",
                    "evidence_urls": [source_url],
                }
                e_added += 1

        return e_added, l_added

    # ------------------------------------------------------------ Novelty, Anti-Loop & Goal-Drift Gate

    def evaluate_prose_turn(self, assistant_text: str, *, used_tool_this_round: bool = False) -> dict:
        """Analyze an assistant prose turn for repetition, stagnation, and info-gain."""
        self.round_num += 1
        max_sim = 0.0
        for prev in self.recent_assistant_texts[-5:]:
            sim = text_similarity(assistant_text, prev)
            if sim > max_sim:
                max_sim = sim

        self.recent_assistant_texts.append((assistant_text or "")[:3000])
        if len(self.recent_assistant_texts) > 8:
            self.recent_assistant_texts.pop(0)

        new_src = len(self.sources) - self._last_round_source_count
        new_ent = len(self.entities) - self._last_round_entity_count
        self._last_round_source_count = len(self.sources)
        self._last_round_entity_count = len(self.entities)

        is_dup = max_sim >= 0.58
        if used_tool_this_round:
            self.consec_no_tool_turns = 0
        else:
            self.consec_no_tool_turns += 1

        if is_dup:
            self.consec_duplicate_turns += 1
        else:
            self.consec_duplicate_turns = 0

        if new_src <= 0 and new_ent <= 0 and not used_tool_this_round:
            self.consec_zero_gain_rounds += 1
        else:
            self.consec_zero_gain_rounds = 0

        # Record concise finding if non-duplicate
        if not is_dup and (assistant_text or "").strip():
            first_lines = " ".join(ln.strip() for ln in assistant_text.strip().splitlines()[:4] if ln.strip())[:320]
            self.findings.append({"round": self.round_num, "summary": first_lines})
            if len(self.findings) > 25:
                self.findings.pop(0)

        # Decide action: "continue" | "force_frontier" | "auto_execute_frontier" | "saturated"
        frontier_rem = len(self.peek_frontier(20))
        if frontier_rem == 0 and self.consec_zero_gain_rounds >= 3:
            decision = "saturated"
        elif (self.consec_no_tool_turns >= 2 or self.consec_duplicate_turns >= 1) and frontier_rem > 0:
            decision = "auto_execute_frontier"
        elif frontier_rem > 0:
            decision = "force_frontier"
        else:
            decision = "continue"

        rec = {
            "round": self.round_num,
            "similarity": max_sim,
            "is_duplicate": is_dup,
            "new_sources": max(0, new_src),
            "new_entities": max(0, new_ent),
            "total_sources": len(self.sources),
            "total_entities": len(self.entities),
            "frontier_remaining": frontier_rem,
            "consec_no_tool": self.consec_no_tool_turns,
            "consec_zero_gain": self.consec_zero_gain_rounds,
            "decision": decision,
        }
        self.round_history.append(rec)
        return rec

    def check_goal_drift(self, cmd: str) -> str | None:
        """Warn if a shell/search command is drifting far off the original user objective."""
        c = (cmd or "").strip()
        if not c or not self.person_subject:
            return None
        # For person lookup, flag unrelated debugging/build commands
        if re.search(r"\b(npm\s+install|node\s+server|cloud\s+run|last-modified|timestamp\s+anomaly|docker\s+build)\b", c, re.I):
            return (
                f"[GOAL-DRIFT ANCHOR] Your original objective is `{self.goal}` (finding & verifying the person/entities). "
                "Do not drift into debugging or hosting someone else's app! Return to verifying profiles, bios, affiliations, and cross-links."
            )
        return None

    # ------------------------------------------------------------ Prompts, Lossless Checkpoints & Living Dossier

    def build_frontier_nudge(self, eval_rec: dict) -> str:
        """Build a concrete, frontier-driven next-round prompt (never a generic 'keep going')."""
        top = self.peek_frontier(4)
        lines = [
            f"[∞ PERSISTENT ENGINE · Round {self.round_num} | Sources: {len(self.sources)} | Entities: {len(self.entities)} | Frontier: {len(self.frontier)}]",
            f"ORIGINAL GOAL ANCHOR: {self.goal}",
        ]
        if eval_rec.get("is_duplicate"):
            lines.append(
                f"⚠ REPETITION BLOCKED (overlap={int(eval_rec['similarity']*100)}% with previous round): "
                "Do NOT restate your previous conclusion. Repeating prose wastes GPU and is forbidden."
            )
        elif eval_rec.get("consec_no_tool", 0) >= 1:
            lines.append("⚠ ZERO TOOL CALLS in the last turn. You MUST gather or verify NEW primary evidence now.")

        if top:
            lines.append("\nHIGHEST-VALUE UNEXPLORED FRONTIER LEADS (pick 1–3 and execute them in bash blocks now):")
            for i, it in enumerate(top, 1):
                lines.append(f"  {i}. `{it.as_bash()}`  — {it.reason} [{it.axis}]")
        else:
            lines.append(
                "\nFrontier queue is empty. Propose a genuinely NEW orthogonal search angle not yet tried, "
                "or cross-verify an unconfirmed claim with a concrete `websearch` / `webread` command."
            )

        if self.visited_queries:
            tried = ", ".join(sorted(self.visited_queries)[-10:])
            lines.append(f"\nALREADY TRIED (do NOT repeat): {tried}")
        lines.append("\nOutput 1–3 concrete ```bash``` blocks with `websearch` / `webread` / `papers` (or verification commands) now.")
        return "\n".join(lines)

    def render_checkpoint_prompt(self) -> str:
        """Lossless structured world-state checkpoint used during context compaction (replaces 220-char truncation!)."""
        lines = [
            "[PERSISTENT WORLD-STATE CHECKPOINT — Lossless Structured Memory]",
            f"ORIGINAL GOAL: {self.goal}",
            f"PROGRESS: Round {self.round_num} | {len(self.sources)} verified sources | {len(self.entities)} discovered entities | {len(self.frontier)} unexplored frontier leads",
            "",
        ]
        if self.entities:
            lines.append("## DISCOVERED ENTITIES & HANDLES")
            for ent in list(self.entities.values())[:20]:
                lines.append(f"- **{ent['label']}** ({ent['kind']}): {ent['url']} — {ent['notes']}")
            lines.append("")
        if self.sources:
            lines.append("## VERIFIED SOURCES LEDGER (DO NOT RE-FETCH)")
            ranked = sorted(self.sources.values(), key=lambda x: (-int(bool(x.get("read"))), -float(x.get("utility") or 0)))
            for s in ranked[:20]:
                tag = "READ" if s.get("read") else "SNIPPET"
                lines.append(f"- [{tag}] {s['title']} ({s['url']}) — {s['snippet'][:180]}")
            lines.append("")
        top = self.peek_frontier(6)
        if top:
            lines.append("## TOP UNEXPLORED FRONTIER QUEUE (NEXT ACTIONS)")
            for it in top:
                lines.append(f"- `{it.as_bash()}` ({it.reason})")
            lines.append("")
        if self.visited_queries:
            lines.append("## QUERIES ALREADY EXECUTED (DO NOT REPEAT)")
            lines.append(", ".join(sorted(self.visited_queries)[-24:]))
        return "\n".join(lines)

    def render_dossier_md(self, *, status: str = "running") -> str:
        """Render a clean, production-grade cited Markdown dossier updated live every round."""
        elapsed = int(max(0, time.time() - self.started_ts))
        lines = [
            f"# Persistent Investigation Dossier: {self.goal}",
            "",
            f"- **Status:** `{status}` | **Rounds:** {self.round_num} | **Elapsed:** {elapsed}s",
            f"- **Coverage:** {len(self.sources)} verified unique sources | {len(self.entities)} entities/profiles | {len(self.visited_queries)} queries executed | {len(self.frontier)} frontier leads remaining",
            "",
        ]
        if self.entities:
            lines.append("## Discovered Entities & Profiles")
            lines.append("| Entity | Type | Primary Link | Attribution |")
            lines.append("|---|---|---|---|")
            for ent in list(self.entities.values())[:30]:
                lines.append(f"| {ent['label']} | {ent['kind']} | [{ent['url']}]({ent['url']}) | {ent['notes']} |")
            lines.append("")

        if self.sources:
            lines.append("## Verified Sources Ledger")
            ranked = sorted(self.sources.values(), key=lambda x: (-int(bool(x.get("read"))), -float(x.get("utility") or 0)))
            for idx, s in enumerate(ranked[:40], 1):
                badge = "Read in full" if s.get("read") else f"Indexed ({s.get('via')})"
                lines.append(f"{idx}. **[{s['title']}]({s['url']})** — `{badge}` (utility {int(round(float(s.get('utility') or 0)*100))}%)")
                if s.get("snippet"):
                    lines.append(f"   > {s['snippet'][:280]}")
            lines.append("")

        if self.findings:
            lines.append("## Round-by-Round Synthesis Log")
            for f in self.findings[-12:]:
                lines.append(f"- **Round {f['round']}:** {f['summary']}")
            lines.append("")

        top = self.peek_frontier(10)
        if top:
            lines.append("## Remaining Unexplored Frontier")
            for it in top:
                lines.append(f"- `{it.as_bash()}` — {it.reason}")
            lines.append("")

        if self.rejected:
            lines.append("## Filtered False Positives / Name Collisions")
            for r in self.rejected[-10:]:
                lines.append(f"- `{r['target']}` ({r['reason']})")
            lines.append("")

        return "\n".join(lines).strip() + "\n"

    def snapshot(self) -> dict:
        return {
            "goal": self.goal,
            "mode": self.mode,
            "person_subject": self.person_subject,
            "round_num": self.round_num,
            "elapsed_s": round(time.time() - self.started_ts, 1),
            "counts": {
                "sources": len(self.sources),
                "entities": len(self.entities),
                "visited_queries": len(self.visited_queries),
                "visited_urls": len(self.visited_urls),
                "frontier_remaining": len(self.peek_frontier(50)),
                "rejected": len(self.rejected),
            },
            "frontier": [it.to_dict() for it in self.peek_frontier(12)],
            "entities": list(self.entities.values())[:30],
            "round_history": self.round_history[-25:],
        }

    def save_artifacts(self, *, status: str = "running") -> None:
        if self.work_dir is None:
            return
        try:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            (self.work_dir / "PERSISTENT_DOSSIER.md").write_text(self.render_dossier_md(status=status), encoding="utf-8")
            (self.work_dir / "persistent_state.json").write_text(
                json.dumps(self.snapshot(), indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass
