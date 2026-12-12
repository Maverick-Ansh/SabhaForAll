"""Ira Personal Memory: Anthropic-style /memories file system + Background Dreaming Consolidation.

Architecture:
- Persistent structured memory store in <data>/ira/memories/*.md:
    profile.md      who the owner is (name, home city, role, long-term goals)
    preferences.md  taste, budgets, favorite spots, communication style, dislikes
    people.md       important people, relationships, context
    projects.md     active codebases, papers, launches, ongoing work
    habits.md       schedules, routines, preferred check-in & alert style
- Episodic buffer in <data>/ira/episodes.jsonl (short-term working log).
- Memory Tool operations (view, create, str_replace, delete) with strict path-traversal protection.
- Just-in-Time retrieval (context_for) so prompts stay lean rather than dumping all history.
- Background Consolidation ("Dreaming"): reviews unconsolidated episodes, filters for salience
  (discards transient noise), reconciles contradictions (replaces stale lines instead of duplicating),
  and writes a transparent audit entry to <data>/ira/dream_log.jsonl.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Awaitable, Callable

from .util import ApiError, now, short

DEFAULT_FILES: dict[str, tuple[str, str]] = {
    "profile.md": (
        "Profile",
        "# Owner Profile\n\n"
        "- Name: (tell Ira your name)\n"
        "- City / Timezone: Asia/Kolkata\n"
        "- Core focus: \n",
    ),
    "preferences.md": (
        "Preferences & Taste",
        "# Preferences & Taste\n\n"
        "- Communication style: concise, direct, actionable\n"
        "- Budgets & constraints: \n"
        "- Likes / Dislikes: \n",
    ),
    "people.md": (
        "People",
        "# People\n\n"
        "*(Important people, teammates, family, and context Ira should remember.)*\n",
    ),
    "projects.md": (
        "Active Projects",
        "# Active Projects\n\n"
        "*(Repos, papers, launches, and ongoing tracks.)*\n",
    ),
    "habits.md": (
        "Habits & Schedule",
        "# Habits & Schedule\n\n"
        "- Preferred alert channel: ntfy / Telegram\n"
        "- Quiet hours: \n",
    ),
}

FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,40}\.md$")

DREAM_SYSTEM = (
    "You are Ira's Memory Consolidator (background 'dreaming' cycle). "
    "Review recent episodic interactions alongside the owner's persistent /memories/*.md files. "
    "Apply strict SALIENCE FILTERING: keep only durable facts, preferences, budgets, locations, "
    "people, ongoing projects, explicit 'remember' instructions, or corrections. "
    "DISCARD one-off transient chatter, temporary errors, or stale assumptions. "
    "RECONCILE CONTRADICTIONS: if a newer episode supersedes an older bullet (e.g., new budget, "
    "new city, finished project, or 'forget X'), use 'replace' or 'prune' so stale memory never lingers. "
    "Return STRICT JSON ONLY."
)

DREAM_PROMPT = """CURRENT MEMORY FILES:
{current_files}

RECENT UNCONSOLIDATED EPISODES ({n_ep} items):
{episodes}

Output JSON with concise, high-signal updates (empty lists if nothing durable changed):
{{
  "summary": "1 crisp sentence describing what Ira refined during this dream cycle",
  "ops": [
    {{"op": "add", "file": "preferences.md", "line": "- Budget for 2BHK near Indiranagar: up to 45k/mo"}},
    {{"op": "replace", "file": "profile.md", "old": "- City: Mumbai", "new": "- City: Bengaluru"}},
    {{"op": "prune", "file": "projects.md", "match": "old finished task phrase"}}
  ]
}}"""


def _safe_name(name: str) -> str:
    n = str(name or "").strip().lower()
    if not n.endswith(".md"):
        n += ".md"
    if "/" in n or "\\" in n or ".." in n or not FILE_RE.fullmatch(n):
        raise ApiError(400, f"invalid memory file name: {name!r}")
    return n


def _extract_json(text: str) -> dict | None:
    s = str(text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S)
    if m:
        s = m.group(1)
    else:
        i, j = s.find("{"), s.rfind("}")
        if i >= 0 and j > i:
            s = s[i : j + 1]
    try:
        d = json.loads(s)
        return d if isinstance(d, dict) else None
    except ValueError:
        return None


class IraMemory:
    """Persistent /memories store + episodic buffer + background dreaming consolidation."""

    def __init__(self, base_dir: Path):
        self.base = Path(base_dir)
        self.mem_dir = self.base / "memories"
        self.mem_dir.mkdir(parents=True, exist_ok=True)
        self.episodes_path = self.base / "episodes.jsonl"
        self.dream_log_path = self.base / "dream_log.jsonl"
        self.meta_path = self.base / "memory_meta.json"
        self._ensure_defaults()
        self.meta = self._load_meta()

    def _ensure_defaults(self) -> None:
        for fname, (_, template) in DEFAULT_FILES.items():
            p = self.mem_dir / fname
            if not p.exists():
                p.write_text(template, encoding="utf-8")

    def _load_meta(self) -> dict:
        try:
            d = json.loads(self.meta_path.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except (OSError, ValueError):
            pass
        return {"last_dream_ts": 0.0, "dream_count": 0, "consolidated_offset": 0}

    def _save_meta(self) -> None:
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.meta, indent=1), encoding="utf-8")
        tmp.replace(self.meta_path)

    # ------------------------------------------------------------ memory tool ops

    def list_files(self) -> list[dict]:
        out = []
        order = list(DEFAULT_FILES.keys())
        paths = sorted(
            self.mem_dir.glob("*.md"),
            key=lambda p: (order.index(p.name) if p.name in order else 99, p.name),
        )
        for p in paths:
            text = p.read_text("utf-8", errors="replace")
            bullets = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("- ") and not ln.strip().endswith(":")]
            title = DEFAULT_FILES.get(p.name, (p.stem.title(), ""))[0]
            out.append({
                "name": p.name,
                "title": title,
                "content": text,
                "facts": len(bullets),
                "updated_ts": round(p.stat().st_mtime, 1),
            })
        return out

    def view(self, name: str) -> str:
        fn = _safe_name(name)
        p = self.mem_dir / fn
        if not p.exists():
            raise ApiError(404, f"memory file not found: {fn}")
        return p.read_text("utf-8", errors="replace")

    def write(self, name: str, content: str) -> dict:
        fn = _safe_name(name)
        text = str(content or "")
        if len(text) > 40_000:
            raise ApiError(400, "memory file too large (max 40 KB)")
        p = self.mem_dir / fn
        tmp = p.with_suffix(".md.tmp")
        tmp.write_text(text.rstrip() + "\n", encoding="utf-8")
        tmp.replace(p)
        return {"name": fn, "content": p.read_text("utf-8"), "updated_ts": now()}

    def str_replace(self, name: str, old_str: str, new_str: str) -> bool:
        fn = _safe_name(name)
        p = self.mem_dir / fn
        if not p.exists() or not old_str:
            return False
        text = p.read_text("utf-8", errors="replace")
        if old_str not in text:
            return False
        updated = text.replace(old_str, new_str, 1)
        self.write(fn, updated)
        return True

    def add_line(self, name: str, line: str) -> bool:
        fn = _safe_name(name)
        p = self.mem_dir / fn
        clean = str(line or "").strip()
        if not clean:
            return False
        if not clean.startswith("- "):
            clean = "- " + clean
        text = p.read_text("utf-8", errors="replace") if p.exists() else f"# {fn[:-3].title()}\n\n"
        # Prevent exact/case-insensitive duplicates
        norm = clean.lower()
        for existing in text.splitlines():
            if existing.strip().lower() == norm:
                return False
        # Replace empty placeholder if key prefix matches (e.g. "- Name: (tell Ira...)")
        key_prefix = clean.split(":", 1)[0].lower() + ":" if ":" in clean else ""
        lines = text.splitlines()
        replaced = False
        if key_prefix and len(key_prefix) > 3:
            for idx, ln in enumerate(lines):
                if ln.strip().lower().startswith(key_prefix):
                    lines[idx] = clean
                    replaced = True
                    break
        if not replaced:
            lines.append(clean)
        self.write(fn, "\n".join(lines))
        return True

    def prune_matching(self, name: str, phrase: str) -> int:
        fn = _safe_name(name)
        p = self.mem_dir / fn
        if not p.exists() or not phrase or len(phrase.strip()) < 3:
            return 0
        needle = phrase.strip().lower()
        lines = p.read_text("utf-8", errors="replace").splitlines()
        kept, removed = [], 0
        for ln in lines:
            if ln.strip().startswith("- ") and needle in ln.lower():
                removed += 1
            else:
                kept.append(ln)
        if removed:
            self.write(fn, "\n".join(kept))
        return removed

    def delete(self, name: str) -> bool:
        fn = _safe_name(name)
        if fn in DEFAULT_FILES:
            # Reset default file cleanly rather than removing core slot
            self.write(fn, DEFAULT_FILES[fn][1])
            return True
        p = self.mem_dir / fn
        if p.exists():
            p.unlink()
            return True
        return False

    # ------------------------------------------------------------ episodic buffer

    def record_episode(self, kind: str, text: str, meta: dict | None = None) -> dict:
        ep = {
            "ts": now(),
            "kind": str(kind or "chat"),
            "text": short(str(text or "").strip(), 1200),
            "meta": meta or {},
        }
        with open(self.episodes_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(ep, ensure_ascii=False) + "\n")
        return ep

    def all_episodes(self, limit: int = 200) -> list[dict]:
        if not self.episodes_path.exists():
            return []
        rows = []
        for ln in self.episodes_path.read_text("utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
        return rows[-limit:]

    def unconsolidated_episodes(self) -> tuple[list[dict], int]:
        if not self.episodes_path.exists():
            return [], 0
        lines = [ln for ln in self.episodes_path.read_text("utf-8", errors="replace").splitlines() if ln.strip()]
        off = int(self.meta.get("consolidated_offset") or 0)
        if off > len(lines):
            off = 0
        eps = []
        for ln in lines[off:]:
            try:
                eps.append(json.loads(ln))
            except ValueError:
                continue
        return eps, len(lines)

    def dream_logs(self, limit: int = 20) -> list[dict]:
        if not self.dream_log_path.exists():
            return []
        out = []
        for ln in self.dream_log_path.read_text("utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
        return list(reversed(out[-limit:]))

    # ------------------------------------------------------------ just-in-time context

    def context_for(self, query: str = "", max_chars: int = 2600) -> str:
        """Build lean, just-in-time memory context for Ira's prompts."""
        q_words = {w for w in re.findall(r"[a-z0-9]{3,}", (query or "").lower())}
        files = self.list_files()
        chunks: list[str] = []
        used = 0
        # Always prioritize profile + preferences; include other files ranked by keyword overlap
        def score(f: dict) -> tuple[int, int]:
            base = 2 if f["name"] in ("profile.md", "preferences.md") else 0
            hits = sum(1 for w in q_words if w in f["content"].lower()) if q_words else 1
            return (base + min(hits, 5), f["facts"])

        for f in sorted(files, key=score, reverse=True):
            body = f["content"].strip()
            if not body:
                continue
            block = f"### /memories/{f['name']}\n{body}\n"
            if used + len(block) > max_chars:
                rem = max_chars - used
                if rem > 160:
                    chunks.append(block[:rem] + "…")
                break
            chunks.append(block)
            used += len(block)

        uncons, _ = self.unconsolidated_episodes()
        if uncons:
            recent = "\n".join(f"- [{e.get('kind')}] {short(e.get('text', ''), 160)}" for e in uncons[-5:])
            tail = f"### Recent notes (not yet consolidated)\n{recent}\n"
            if used + len(tail) <= max_chars + 600:
                chunks.append(tail)
        return "\n".join(chunks)

    def summary(self) -> dict:
        files = self.list_files()
        uncons, total_ep = self.unconsolidated_episodes()
        return {
            "files": files,
            "total_facts": sum(f["facts"] for f in files),
            "pending_episodes": len(uncons),
            "total_episodes": total_ep,
            "last_dream_ts": float(self.meta.get("last_dream_ts") or 0.0),
            "dream_count": int(self.meta.get("dream_count") or 0),
            "dream_log": self.dream_logs(15),
        }

    # ------------------------------------------------------------ dreaming consolidation

    def _heuristic_ops(self, episodes: list[dict]) -> tuple[str, list[dict]]:
        """Deterministic salience extractor used in --demo mode or when no LLM is ready."""
        ops: list[dict] = []
        for ep in episodes:
            txt = str(ep.get("text") or "").strip()
            low = txt.lower()
            # Explicit forget / prune
            m_forget = re.search(r"\b(?:forget|remove|drop)\s+(?:that\s+)?(.{4,90})", txt, re.I)
            if m_forget:
                phrase = m_forget.group(1).strip(" .!?,;")
                for fn in ("preferences.md", "profile.md", "projects.md", "people.md", "habits.md"):
                    ops.append({"op": "prune", "file": fn, "match": phrase})
                continue
            # Explicit remember
            m_rem = re.search(r"\bremember(?:\s+that)?\s+(.{4,180})", txt, re.I)
            if m_rem:
                fact = m_rem.group(1).strip(" .!")
                target = "preferences.md"
                if any(k in low for k in ("my name is", "i live in", "i am a ", "timezone", "from ")):
                    target = "profile.md"
                elif any(k in low for k in ("mom", "dad", "friend", "boss", "partner", "sister", "brother", "colleague")):
                    target = "people.md"
                elif any(k in low for k in ("repo", "github", "project", "paper", "launch", "sabha")):
                    target = "projects.md"
                elif any(k in low for k in ("every day", "morning", "night", "routine", "remind", "quiet")):
                    target = "habits.md"
                ops.append({"op": "add", "file": target, "line": f"- {fact}"})
                continue
            # Implicit durable signals (budget, city, name, preference)
            m_name = re.search(r"\bmy name is\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)", txt)
            if m_name:
                ops.append({"op": "add", "file": "profile.md", "line": f"- Name: {m_name.group(1)}"})
            m_budget = re.search(r"\b(?:under|budget(?:\s+is)?|max)\s+(?:₹|rs\.?|inr|\$)?\s*(\d+[kK]?(?:\s*(?:per month|/mo|k))?)", txt, re.I)
            if m_budget:
                ops.append({"op": "add", "file": "preferences.md", "line": f"- Budget note: {short(txt, 110)}"})
            m_like = re.search(r"\bi\s+(?:prefer|love|hate|dislike|always want)\s+(.{4,100})", txt, re.I)
            if m_like:
                ops.append({"op": "add", "file": "preferences.md", "line": f"- Preference: {m_like.group(0).strip(' .!')}"})
        summary = (
            f"Reviewed {len(episodes)} episode(s); distilled {len(ops)} durable update(s)."
            if ops else f"Reviewed {len(episodes)} episode(s); no new durable facts needed."
        )
        return summary, ops

    async def dream(self, llm_call: Callable[[str, str], Awaitable[str]] | None = None, force: bool = False) -> dict:
        """Run one Anthropic-style memory consolidation ('dreaming') cycle."""
        eps, total_lines = self.unconsolidated_episodes()
        if not eps and not force:
            return {
                "ok": True,
                "skipped": True,
                "summary": "Nothing new to consolidate yet.",
                "changes": [],
                "pruned": 0,
            }
        # If force=True with no new episodes, review last 10 episodes for refinement
        review = eps if eps else self.all_episodes(10)
        if not review:
            return {"ok": True, "skipped": True, "summary": "No episodes recorded yet.", "changes": [], "pruned": 0}

        summary = ""
        ops: list[dict] = []
        if llm_call is not None:
            current_blob = "\n\n".join(f"### {f['name']}\n{f['content']}" for f in self.list_files())
            ep_blob = "\n".join(
                f"{i + 1}. [{e.get('kind')}] {e.get('text')}" for i, e in enumerate(review[-30:])
            )
            prompt = DREAM_PROMPT.format(current_files=current_blob, n_ep=len(review[-30:]), episodes=ep_blob)
            try:
                raw = await llm_call(DREAM_SYSTEM, prompt)
                parsed = _extract_json(raw)
                if parsed and isinstance(parsed.get("ops"), list):
                    summary = str(parsed.get("summary") or "").strip()
                    ops = [o for o in parsed["ops"] if isinstance(o, dict)]
            except Exception:
                ops = []

        if not ops:
            h_sum, h_ops = self._heuristic_ops(review)
            ops = h_ops
            if not summary:
                summary = h_sum

        applied: list[str] = []
        pruned = 0
        for op in ops[:25]:
            kind = str(op.get("op") or "").lower()
            try:
                fn = _safe_name(str(op.get("file") or "preferences.md"))
            except ApiError:
                continue
            if kind == "add":
                line = str(op.get("line") or "").strip()
                if line and self.add_line(fn, line):
                    applied.append(f"+ {fn}: {short(line, 90)}")
            elif kind == "replace":
                old = str(op.get("old") or "")
                new = str(op.get("new") or "")
                if old and new and self.str_replace(fn, old, new):
                    applied.append(f"~ {fn}: {short(old, 40)} → {short(new, 50)}")
                elif new and self.add_line(fn, new):
                    applied.append(f"+ {fn}: {short(new, 90)}")
            elif kind == "prune":
                match = str(op.get("match") or op.get("old") or "").strip()
                n = self.prune_matching(fn, match)
                if n:
                    pruned += n
                    applied.append(f"- {fn}: pruned {n} stale item(s) matching '{short(match, 40)}'")

        if not summary:
            summary = (
                f"Consolidated {len(review)} episode(s): {len(applied)} refinement(s), {pruned} pruned."
                if applied else f"Reviewed {len(review)} episode(s); memory is already clean."
            )

        entry = {
            "ts": now(),
            "episodes_reviewed": len(review),
            "changes": applied,
            "pruned": pruned,
            "summary": summary,
        }
        with open(self.dream_log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        self.meta["last_dream_ts"] = entry["ts"]
        self.meta["dream_count"] = int(self.meta.get("dream_count") or 0) + 1
        self.meta["consolidated_offset"] = total_lines
        self._save_meta()
        return {"ok": True, "skipped": False, **entry}
