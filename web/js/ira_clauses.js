// Clause sealer: turns streamed answer text into speakable clauses as early as it safely can.
//
// The first clause is what decides how soon she starts talking, so it is sealed eagerly: a complete short
// sentence, else the first natural break (, ; : —) after 4 words, else any word boundary once 10 words or
// 650 ms have gone by with at least 4 complete words. Later clauses are a sentence or 10–24 words.
// Never cut inside a number (3.5, 22,000, 5:30), an abbreviation (e.g., Dr., U.S.), or a word still
// arriving. Text that should not be read aloud (links, code, citation marks, markdown, tables) is dropped
// from speech only; the screen keeps it. Acting tags like [warm] stay attached to the text they colour.
//
// createClauseSealer({ onClause, firstWaitMs, timers }) -> { push(text), finish(), cancel() }

const ABBREV = new Set(
  'mr mrs ms dr prof sr jr st vs etc eg e.g ie i.e no approx inc ltd co corp jan feb mar apr jun jul aug sep sept oct nov dec u.s u.k a.m p.m fig'.split(
    ' ',
  ),
);
const SENT_END = /[.!?…।。！？]/;
const SOFT_BREAK = /[,;:—–]/;

// Speech-only cleanup of one sealed clause.
export function speakable(text) {
  return String(text || '')
    .replace(/```[\s\S]*?(```|$)/g, ' ') // code blocks
    .replace(/`[^`]*`/g, (m) => (m.length <= 24 ? m.slice(1, -1) : ' ')) // short inline code reads fine
    .replace(/!?\[([^\]]+)\]\((?:[^)]+)\)/g, '$1') // markdown links -> their text
    .replace(/https?:\/\/\S+/g, ' ') // bare links
    .replace(/\[(\d+(?:[,–-]\d+)*)\]/g, ' ') // citation marks [3] [1,2]
    .replace(/^\s*\|.*\|\s*$/gm, ' ') // table rows
    .replace(/^\s{0,3}(#{1,6}|[-*+]|\d+[.)])\s+/gm, '') // headings, bullets
    .replace(/[*_~#>]+/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

const hasWords = (s) => /[\p{L}\p{N}]/u.test(String(s).replace(/\[[a-z]+\]/gi, ''));
const wordCount = (s) => (String(s).replace(/\[[a-z]+\]/gi, ' ').match(/[\p{L}\p{N}][\p{L}\p{N}'’.-]*/gu) || []).length;

// Index just after a safe sentence end in `buf` at or after `from`, or -1. `final` = no more text is coming.
function sentenceEnd(buf, from, final) {
  for (let i = from; i < buf.length; i++) {
    const ch = buf[i];
    if (!SENT_END.test(ch)) continue;
    let j = i + 1;
    while (j < buf.length && /[.!?…"'”’)\]]/.test(buf[j])) j++; // "...", "?!", closing quotes
    if (j >= buf.length) {
      if (final) return j;
      return -1; // might be "3." of "3.5" or "e." of "e.g." still arriving
    }
    if (!/\s/.test(buf[j])) continue; // 3.5, e.g.x, U.S.
    if (ch === '.') {
      const before = buf.slice(0, i).match(/([\p{L}.]+)$/u)?.[1]?.toLowerCase() || '';
      if (ABBREV.has(before) || /^\p{L}$/u.test(before)) continue; // Dr. / e.g. / initials
      if (/\d$/.test(buf.slice(0, i)) && /^\s*\d/.test(buf.slice(j))) continue; // "version 3. 5" stays safe
    }
    return j;
  }
  return -1;
}

// Index of the end of the last complete word before `limit`, avoiding a cut inside a number.
function wordBoundary(buf, limit) {
  let k = Math.min(limit, buf.length);
  // the very end of the buffer is a word still arriving unless followed by whitespace
  while (k > 0 && !/\s/.test(buf[k] ?? '')) k--;
  while (k > 0) {
    const left = buf.slice(0, k).trimEnd();
    if (!/[\d₹$€£]$/.test(left) || !/^\s*[\d,.:%]/.test(buf.slice(k))) return left.length;
    k = left.lastIndexOf(' ');
  }
  return -1;
}

export function createClauseSealer({ onClause, firstWaitMs = 650, timers = globalThis } = {}) {
  let buf = '';
  let sealed = 0; // clauses emitted
  let firstAt = 0;
  let timer = null;
  let done = false;
  let inCode = false;
  let ticks = ''; // trailing backticks held until we know whether they open a fence

  function emit(raw) {
    const text = speakable(raw);
    if (!hasWords(text)) return;
    sealed++;
    onClause?.(text);
  }

  function cut(at) {
    const head = buf.slice(0, at);
    buf = buf.slice(at).replace(/^\s+/, '');
    emit(head);
  }

  function trySeal(final = false) {
    for (;;) {
      if (!buf.trim()) return;
      const first = sealed === 0;
      const end = sentenceEnd(buf, 0, final);
      if (end > 0) {
        const n = wordCount(buf.slice(0, end));
        if (n <= 24 || !first) {
          if (n > 24) {
            // a run-on sentence: speak it in pieces at soft breaks
            const soft = softCut(buf, 24);
            if (soft > 0) {
              cut(soft);
              continue;
            }
          }
          cut(end);
          continue;
        }
      }
      if (first) {
        const soft = softCut(buf, 8, 4);
        if (soft > 0) {
          cut(soft);
          continue;
        }
        if (wordCount(buf) >= 11) {
          const b = wordBoundary(buf, nthWordEnd(buf, 10));
          if (b > 0) {
            cut(b);
            continue;
          }
        }
      } else if (wordCount(buf) > 24 || buf.length > 150) {
        const soft = softCut(buf, 24, 10);
        const b = soft > 0 ? soft : wordBoundary(buf, Math.min(150, nthWordEnd(buf, 20)));
        if (b > 0) {
          cut(b);
          continue;
        }
      }
      if (final) {
        emit(buf);
        buf = '';
      }
      return;
    }
  }

  // End of the first soft break (, ; : —) that has between `min` and `max` words before it.
  function softCut(s, max, min = 4) {
    for (let i = 0; i < s.length; i++) {
      if (!SOFT_BREAK.test(s[i])) continue;
      if (s[i] === ',' && /\d$/.test(s.slice(0, i)) && /^\d/.test(s.slice(i + 1))) continue; // 22,000
      if (s[i] === ':' && /\d$/.test(s.slice(0, i)) && /^\d/.test(s.slice(i + 1))) continue; // 5:30
      if (i + 1 >= s.length) return -1; // the break char just arrived; wait for what follows
      const n = wordCount(s.slice(0, i));
      if (n > max) return -1;
      if (n >= min && /\s/.test(s[i + 1])) return i + 1;
    }
    return -1;
  }

  function nthWordEnd(s, n) {
    const re = /[\p{L}\p{N}][\p{L}\p{N}'’.-]*/gu;
    let m,
      k = 0;
    while ((m = re.exec(s))) if (++k === n) return m.index + m[0].length;
    return s.length;
  }

  function arm() {
    if (timer || sealed || done) return;
    timer = timers.setTimeout(() => {
      timer = null;
      if (sealed || done) return;
      // Waited long enough for the first clause: take any safe word boundary with >= 4 words.
      if (wordCount(buf) >= 5) {
        const b = wordBoundary(buf, buf.length);
        if (b > 0 && wordCount(buf.slice(0, b)) >= 4) cut(b);
      }
      trySeal();
      if (!sealed) arm();
    }, Math.max(60, firstWaitMs - (Date.now() - firstAt)));
  }

  return {
    push(text) {
      if (done || !text) return;
      // Code blocks are never spoken; track fences across pushes (a fence can arrive split: "``" + "`py").
      let t = ticks + String(text);
      ticks = '';
      const tail = t.match(/`{1,2}$/);
      if (tail && !t.endsWith('```')) {
        ticks = tail[0];
        t = t.slice(0, -ticks.length);
      }
      let out = '';
      while (t) {
        const f = t.indexOf('```');
        if (f < 0) {
          if (!inCode) out += t;
          break;
        }
        if (!inCode) out += t.slice(0, f);
        inCode = !inCode;
        t = t.slice(f + 3);
      }
      if (!out) return;
      if (!firstAt) firstAt = Date.now();
      buf += out;
      trySeal();
      arm();
    },
    finish() {
      if (done) return;
      if (ticks && !inCode) buf += ticks;
      ticks = '';
      if (timer) timers.clearTimeout(timer);
      timer = null;
      trySeal(true);
      done = true;
    },
    cancel() {
      done = true;
      if (timer) timers.clearTimeout(timer);
      timer = null;
      buf = '';
    },
    get count() {
      return sealed;
    },
  };
}
