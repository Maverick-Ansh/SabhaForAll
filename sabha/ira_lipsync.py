"""Production-grade Lip-Sync & Acting Timeline Engine for Ira.

Converts Microsoft Edge Neural TTS (`edge-tts`) WordBoundary / SentenceBoundary timestamps
+ inline acting cues ([warm], [happy], [excited], [laugh], [think], [curious], [focused], [surprised],
[concerned], [sad], [playful], [proud], [shy]) into millisecond-exact:
  - visemes:  [{t, d, v, open}]  where v in ('closed', 'fv', 'mid', 'ee', 'oo', 'aa')
  - emotions: [{t, d, emo}]      aligned to the exact spoken word milliseconds
  - words:    [{t, d, text}]     for synced word/caption highlighting

Viseme timing follows standard 6-shape Pixar/Disney facial animation principles:
- Bilabials (M/B/P) and inter-word pauses >= 45ms snap cleanly to 'closed'
- Rounded vowels & glides (OO/OH/OW/W/U) hit 'oo' (pursed O-shape)
- Wide front vowels (EE/EA/IH/I/E/Y) hit 'ee' (wide smiling mouth)
- Open low vowels (AA/AH/AW/AI/A) hit 'aa' (full jaw drop)
- Labiodentals/dentals (F/V/TH) hit 'fv'
- Alveolar/velar transitions (T/D/N/L/R/S/K/G/Z/CH/SH) hit 'mid'
"""

from __future__ import annotations

import re

# Moods the web face rig can act (web/js/ira_avatar.js MOODS), plus a few spoken aliases.
EMOTIONS = ("idle", "warm", "happy", "excited", "laugh", "think", "curious", "focused",
            "surprised", "concerned", "sad", "playful", "proud", "shy")
ALIASES = {"calm": "idle", "thinking": "think", "laughing": "laugh", "caring": "concerned"}
TAG_RE = re.compile(r"\[(" + "|".join(EMOTIONS + tuple(ALIASES)) + r")\]", re.I)

OPENNESS = {
    "closed": 0.0,
    "fv": 0.22,
    "mid": 0.45,
    "ee": 0.62,
    "oo": 0.72,
    "aa": 1.0,
}

# Ordered grapheme -> (viseme, relative_weight) rules (longest matches first)
RULES: list[tuple[str, str, float]] = [
    ("igh", "aa", 1.5),
    ("tion", "mid", 1.3),
    ("sion", "mid", 1.3),
    ("tch", "mid", 0.7),
    ("oo", "oo", 1.6),
    ("ou", "oo", 1.5),
    ("ow", "oo", 1.5),
    ("oa", "oo", 1.5),
    ("ew", "oo", 1.5),
    ("ue", "oo", 1.4),
    ("ee", "ee", 1.6),
    ("ea", "ee", 1.5),
    ("ie", "ee", 1.4),
    ("ey", "ee", 1.4),
    ("ai", "ee", 1.4),
    ("ay", "ee", 1.4),
    ("aw", "aa", 1.6),
    ("au", "aa", 1.5),
    ("ar", "aa", 1.4),
    ("or", "oo", 1.4),
    ("er", "mid", 1.1),
    ("ir", "mid", 1.1),
    ("ur", "oo", 1.2),
    ("qu", "oo", 1.1),
    ("ph", "fv", 0.75),
    ("th", "fv", 0.75),
    ("sh", "oo", 0.8),
    ("ch", "mid", 0.75),
    ("wh", "oo", 0.85),
    ("ck", "mid", 0.6),
    ("ng", "mid", 0.7),
    ("m", "closed", 0.72),
    ("b", "closed", 0.62),
    ("p", "closed", 0.62),
    ("f", "fv", 0.7),
    ("v", "fv", 0.7),
    ("w", "oo", 0.9),
    ("o", "oo", 1.45),
    ("u", "oo", 1.35),
    ("a", "aa", 1.55),
    ("e", "ee", 1.25),
    ("i", "ee", 1.25),
    ("y", "ee", 1.1),
    ("h", "mid", 0.55),
    ("s", "mid", 0.65),
    ("z", "mid", 0.65),
    ("t", "mid", 0.55),
    ("d", "mid", 0.55),
    ("n", "mid", 0.6),
    ("l", "mid", 0.65),
    ("r", "oo", 0.7),
    ("k", "mid", 0.55),
    ("c", "mid", 0.55),
    ("g", "mid", 0.55),
    ("j", "mid", 0.65),
    ("x", "mid", 0.7),
]


def norm_emotion(tag: str) -> str:
    t = str(tag or "").strip().lower()
    t = ALIASES.get(t, t)
    return t if t in EMOTIONS else "idle"


def detect_sentence_emotion(text: str) -> str:
    s = str(text or "").lower()
    if re.search(r"\b(haha+|hehe+|lol|lmao)\b", s):
        return "laugh"
    if re.search(r"\b(wow|whoa|woah|no way|oh my|seriously\?|really\?!)", s):
        return "surprised"
    if re.search(r"\b(sorry|unfortunately|oh no|that sounds (hard|tough|rough)|i understand|take care|get some rest|hang in there)", s):
        return "concerned"
    if re.search(r"\b(just kidding|guess what|wink|tease|sneaky)\b|;\)", s):
        return "playful"
    if re.search(r"\b(proud|nailed it|well done|congrats|congratulations|you did it)", s):
        return "proud"
    if re.search(r"[!]|awesome|great|yay|let'?s go|amazing|love|excited|perfect|done|ship|ready|nice|sweet|crush|chillin|fantastic|boom|yo!", s):
        return "excited"
    if re.search(r"[?]|hmm|wonder|maybe|let me|check|compare|option|scout|find|search|what if|curious|peek", s):
        return "think"
    if re.search(r"analyz|code|repo|bug|error|deadline|urgent|important|warning|schedule|remind|budget|strategy|focus|plan|task|priority|map|debug|log", s):
        return "focused"
    if re.search(r"hey|hello|hi |namaste|welcome|glad|remember|got it|sure|happy|here for you|good morning|good evening|care|dinner|home|friend|understood|noted", s):
        return "warm"
    return "idle"


def parse_acted_text(raw: str) -> tuple[str, list[tuple[int, str]]]:
    """Strip [emotion] tags & markdown for clean speech, returning (clean_text, [(word_idx, emo), ...])."""
    src = str(raw or "")
    src = re.sub(r"https?://\S+", "", src)
    cues: list[tuple[int, str]] = []
    clean_parts: list[str] = []
    word_count = 0
    pos = 0
    for m in TAG_RE.finditer(src):
        chunk = src[pos : m.start()]
        chunk_clean = re.sub(r"[#*_`>\[\]]+", "", chunk)
        if chunk_clean.strip():
            clean_parts.append(chunk_clean)
            word_count += len(re.findall(r"[A-Za-z0-9₹$]+(?:'[A-Za-z]+)?", chunk_clean))
        cues.append((word_count, norm_emotion(m.group(1))))
        pos = m.end()
    tail = re.sub(r"[#*_`>\[\]]+", "", src[pos:])
    if tail.strip():
        clean_parts.append(tail)
    clean = re.sub(r"\s+", " ", " ".join(clean_parts)).strip()[:900]
    return clean, cues


def word_to_visemes(word: str) -> list[tuple[str, float]]:
    """Convert an English word into an ordered sequence of (viseme, relative_weight)."""
    w = re.sub(r"[^a-z]", "", str(word or "").lower())
    if not w:
        return [("closed", 1.0)]
    # Drop silent trailing 'e' on longer words (e.g. "make", "time", "voice")
    if len(w) >= 4 and w.endswith("e") and not w.endswith(("ee", "le", "ye")):
        w = w[:-1]

    raw_seq: list[tuple[str, float]] = []
    i = 0
    while i < len(w):
        matched = False
        for pat, vis, wt in RULES:
            if w.startswith(pat, i):
                raw_seq.append((vis, wt))
                i += len(pat)
                matched = True
                break
        if not matched:
            i += 1

    if not raw_seq:
        return [("mid", 1.0)]

    # Coalesce adjacent identical visemes (preserving weight up to cap) so mouth shapes hold cleanly without jitter
    merged: list[tuple[str, float]] = []
    for vis, wt in raw_seq:
        if merged and merged[-1][0] == vis:
            merged[-1] = (vis, min(2.4, merged[-1][1] + wt * 0.55))
        else:
            merged.append((vis, wt))

    # Cap to at most 5 visemes per word (keeps fast speech crisp and readable, never manic flicker!)
    if len(merged) > 5:
        # Keep vowels & bilabials prioritized while merging weak 'mid' neighbors
        pruned: list[tuple[str, float]] = []
        for vis, wt in merged:
            if len(pruned) >= 5 and vis == "mid":
                pruned[-1] = (pruned[-1][0], pruned[-1][1] + wt * 0.5)
            else:
                pruned.append((vis, wt))
        merged = pruned[:5]
    return merged


def build_timeline(
    clean_text: str,
    cues: list[tuple[int, str]],
    word_bounds: list[dict],
    sentence_bounds: list[dict] | None = None,
) -> dict:
    """Build exact millisecond viseme + emotion timelines from edge-tts boundaries."""
    words: list[dict] = []
    if word_bounds:
        words = word_bounds
    else:
        # Synthesize word timings from sentence_bounds (or crisp ~160 WPM pacing) if voice omitted WordBoundary
        tokens = re.findall(r"[A-Za-z0-9₹$]+(?:'[A-Za-z]+)?|[.!?,;]", clean_text)
        if sentence_bounds:
            # Distribute words across sentence bounds proportionally by character length
            cur_tok = 0
            for sb in sentence_bounds:
                st, sd = float(sb["t"]), max(200.0, float(sb["d"]))
                s_words = re.findall(r"[A-Za-z0-9₹$]+(?:'[A-Za-z]+)?", sb.get("text") or "")
                if not s_words:
                    continue
                tot_c = sum(max(2, len(w)) for w in s_words)
                t_cursor = st
                for w in s_words:
                    wd = sd * (max(2, len(w)) / tot_c)
                    words.append({"t": round(t_cursor), "d": max(65, round(wd * 0.88)), "text": w})
                    t_cursor += wd
        else:
            t_cursor = 60.0
            for tok in tokens:
                if tok in ".!?":
                    t_cursor += 340.0
                elif tok in ",;":
                    t_cursor += 170.0
                else:
                    wd = max(110.0, min(480.0, len(tok) * 56.0))
                    words.append({"t": round(t_cursor), "d": round(wd), "text": tok})
                    t_cursor += wd + 48.0

    # Build viseme events with explicit closed-mouth silence gaps
    visemes: list[dict] = []
    prev_end = 0
    for w in words:
        wt = max(0, int(w["t"]))
        wd = max(55, int(w["d"]))
        # Explicit silence gap -> cleanly close mouth!
        if wt - prev_end >= 45:
            visemes.append({"t": prev_end, "d": wt - prev_end, "v": "closed", "open": 0.0})
        seq = word_to_visemes(w.get("text") or "")
        total_w = sum(x[1] for x in seq) or 1.0
        cur_t = float(wt)
        for idx, (vis, weight) in enumerate(seq):
            seg_d = (wt + wd - cur_t) if idx == len(seq) - 1 else max(28.0, wd * (weight / total_w))
            if seg_d < 15:
                continue
            visemes.append({
                "t": round(cur_t),
                "d": round(seg_d),
                "v": vis,
                "open": OPENNESS.get(vis, 0.45),
            })
            cur_t += seg_d
        prev_end = max(prev_end, wt + wd)

    # Trailing rest closed frame
    visemes.append({"t": prev_end, "d": 400, "v": "closed", "open": 0.0})

    # Build word-aligned emotion timeline
    emotions: list[dict] = []
    if cues and words:
        for i, (widx, emo) in enumerate(cues):
            start_ms = int(words[min(widx, len(words) - 1)]["t"]) if widx < len(words) else prev_end
            if i == 0:
                start_ms = 0
            nxt_widx = cues[i + 1][0] if i + 1 < len(cues) else len(words)
            end_ms = int(words[min(nxt_widx, len(words) - 1)]["t"]) if nxt_widx < len(words) else (prev_end + 300)
            emotions.append({"t": start_ms, "d": max(200, end_ms - start_ms), "emo": emo})
    else:
        # Sentence-by-sentence emotion alignment mapped onto real word timestamps
        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean_text) if s.strip()]
        if sentences and words:
            w_cursor = 0
            for si, sent in enumerate(sentences):
                sw_count = max(1, len(re.findall(r"[A-Za-z0-9₹$]+(?:'[A-Za-z]+)?", sent)))
                start_ms = 0 if si == 0 else int(words[min(w_cursor, len(words) - 1)]["t"])
                end_idx = min(len(words) - 1, w_cursor + sw_count - 1)
                end_ms = int(words[end_idx]["t"] + words[end_idx]["d"])
                emotions.append({
                    "t": start_ms,
                    "d": max(250, end_ms - start_ms),
                    "emo": detect_sentence_emotion(sent),
                })
                w_cursor = min(len(words), w_cursor + sw_count)
        else:
            emotions.append({"t": 0, "d": max(500, prev_end), "emo": detect_sentence_emotion(clean_text)})

    return {
        "duration_ms": prev_end + 150,
        "words": words,
        "visemes": visemes,
        "emotions": emotions,
    }
