// Movable dual floating companions for Sabha (phone + desktop):
//   1) Sabha Go (Agent Navigator): tiny movable orb -> expands into a micro chat terminal
//      with talk + type input that teleports you directly to files, lines, blocks, SeeEverything,
//      or any Sabha view (not just scrolling).
//   2) Idea Scribe (Floating Idea Assistant): tiny movable orb -> expands into a compact
//      assistant that listens (talk or type), structures your ideas faithfully, anchors them
//      to your exact codebase / file / block / line, and exports one Marked Doc for Frontier AI.

import { h, icon, clear, replace } from './dom.js';
import { get, post, del, enc, getToken } from './api.js';
import { toast } from './notify.js';
import { nav } from './nav.js';
import { recordUtterance, transcribe } from './voice.js';

const LS = (k, v) => {
  try {
    if (v === undefined) return JSON.parse(localStorage.getItem(k) || 'null');
    if (v === null) localStorage.removeItem(k);
    else localStorage.setItem(k, JSON.stringify(v));
  } catch { /* ignore */ }
  return null;
};

const isPhone = () => matchMedia('(max-width: 760px)').matches;

// ---------------------------------------------------------------- universal talk-to-text (Web Speech -> Whisper fallback)

function createDictation({ onInterim, onFinal, onState, onError }) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  let active = false;
  let rec = null;
  let whisperRec = null;

  async function start() {
    if (active) { stop(); return; }
    if (SR) {
      try {
        rec = new SR();
        rec.lang = navigator.language || 'en-US';
        rec.interimResults = true;
        rec.continuous = false;
        let finalTxt = '';
        let latestTxt = '';
        rec.onstart = () => { active = true; onState && onState('listening'); };
        rec.onresult = (ev) => {
          let interim = '';
          for (let i = ev.resultIndex; i < ev.results.length; i++) {
            const t = ev.results[i][0].transcript;
            if (ev.results[i].isFinal) finalTxt += (finalTxt ? ' ' : '') + t.trim();
            else interim += t;
          }
          latestTxt = (finalTxt + (interim ? (finalTxt ? ' ' : '') + interim : '')).trim();
          onInterim && onInterim(latestTxt);
        };
        rec.onerror = (ev) => {
          active = false;
          onState && onState('idle');
          if (ev.error && ev.error !== 'no-speech' && ev.error !== 'aborted') {
            onError && onError(`Mic error: ${ev.error}`);
          }
        };
        rec.onend = () => {
          const out = (finalTxt || latestTxt).trim();
          active = false;
          rec = null;
          onState && onState('idle');
          if (out) onFinal && onFinal(out);
        };
        rec.start();
        return;
      } catch {
        rec = null;
      }
    }
    // Fallback: record audio and transcribe via Sabha's Whisper endpoint (/api/voice/stt)
    try {
      active = true;
      onState && onState('listening');
      whisperRec = await recordUtterance({ vad: true, silenceMs: 1100, maxMs: 35000 });
      const blob = await whisperRec.done;
      whisperRec = null;
      if (!blob) { active = false; onState && onState('idle'); return; }
      onState && onState('transcribing');
      const res = await transcribe(blob);
      active = false;
      onState && onState('idle');
      const txt = String((res && res.text) || '').trim();
      if (txt) onFinal && onFinal(txt);
    } catch (e) {
      active = false;
      whisperRec = null;
      onState && onState('idle');
      onError && onError((e && e.message) || 'Could not access microphone');
    }
  }

  function stop() {
    if (rec) { try { rec.stop(); } catch { /* ignore */ } }
    if (whisperRec) { try { whisperRec.stop(); } catch { /* ignore */ } }
    active = false;
    onState && onState('idle');
  }

  return { start, stop, isActive: () => active };
}

// ---------------------------------------------------------------- movable orb helper (touch + mouse, safe bounds)

function makeMovableOrb(btn, storageKey, defaultPos, onTap) {
  let dragging = false;
  let moved = false;
  let startX = 0, startY = 0, origL = 0, origT = 0;

  function bounds() {
    const phone = isPhone();
    const sz = phone ? 40 : 42;
    const padX = phone ? 6 : 10;
    const minY = 58;
    const maxY = Math.max(minY + 10, innerHeight - (phone ? 74 : 18) - sz);
    const maxX = Math.max(padX + 10, innerWidth - padX - sz);
    return { sz, minX: padX, maxX, minY, maxY };
  }

  function applyPos(left, top) {
    const b = bounds();
    const l = Math.max(b.minX, Math.min(b.maxX, Math.round(left)));
    const t = Math.max(b.minY, Math.min(b.maxY, Math.round(top)));
    btn.style.left = l + 'px';
    btn.style.top = t + 'px';
    btn.style.right = 'auto';
    btn.style.bottom = 'auto';
    return { l, t };
  }

  function restore() {
    const saved = LS(storageKey);
    const b = bounds();
    if (saved && typeof saved.rx === 'number' && typeof saved.ry === 'number') {
      applyPos(saved.rx * innerWidth, saved.ry * innerHeight);
    } else {
      const def = defaultPos(b);
      applyPos(def.left, def.top);
    }
  }

  btn.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    dragging = true;
    moved = false;
    startX = e.clientX;
    startY = e.clientY;
    const r = btn.getBoundingClientRect();
    origL = r.left;
    origT = r.top;
    btn.setPointerCapture(e.pointerId);
    btn.classList.add('dragging');
  });

  btn.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    const dx = e.clientX - startX, dy = e.clientY - startY;
    if (!moved && Math.hypot(dx, dy) > 6) moved = true;
    if (moved) applyPos(origL + dx, origT + dy);
  });

  function finish(e) {
    if (!dragging) return;
    dragging = false;
    btn.classList.remove('dragging');
    try { btn.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
    if (moved) {
      const r = btn.getBoundingClientRect();
      LS(storageKey, { rx: +(r.left / Math.max(1, innerWidth)).toFixed(4), ry: +(r.top / Math.max(1, innerHeight)).toFixed(4) });
      return;
    }
    if (e.type !== 'pointercancel') onTap();
  }
  btn.addEventListener('pointerup', finish);
  btn.addEventListener('pointercancel', finish);
  addEventListener('resize', () => restore());
  requestAnimationFrame(() => restore());

  return {
    reset() { LS(storageKey, null); restore(); },
    rect: () => btn.getBoundingClientRect(),
  };
}

// ---------------------------------------------------------------- main component

export function createFloats({ views, getMode }) {
  let openPanel = null; // 'agent' | 'idea' | null
  let fallbackJobId = null;
  let fallbackJobTitle = '';
  let cachedStudies = [];
  let cachedJobs = [];

  const root = h('div.sf-root', { 'aria-label': 'Sabha floating companions' });

  // Helper: position an expanded panel smartly (centered sheet above tabbar on phone; beside orb on desktop)
  function placePanel(panel, orbCtl) {
    if (isPhone()) {
      panel.style.left = '';
      panel.style.top = '';
      panel.style.right = '';
      panel.style.bottom = '';
      return;
    }
    const r = orbCtl.rect();
    const pw = Math.min(360, innerWidth - 24);
    const ph = Math.min(440, innerHeight - 100);
    let left = r.left - pw - 12;
    if (left < 12) left = Math.min(innerWidth - pw - 12, r.right + 12);
    let top = r.top + r.height / 2 - ph / 2;
    top = Math.max(60, Math.min(innerHeight - ph - 14, top));
    panel.style.left = Math.round(left) + 'px';
    panel.style.top = Math.round(top) + 'px';
    panel.style.right = 'auto';
    panel.style.bottom = 'auto';
  }

  function activeCodexCtx() {
    const cx = views && views.codex && views.codex.getContext ? views.codex.getContext() : null;
    if (cx && cx.jobId) return cx;
    return {
      jobId: fallbackJobId,
      jobTitle: fallbackJobTitle,
      subView: 'code',
      file: '',
      blockId: '',
      blockTitle: '',
      lineStart: null,
      globalLine: null,
      notesCount: 0,
    };
  }

  async function ensureCodexJob() {
    const cx = activeCodexCtx();
    if (cx.jobId) return cx;
    try {
      const res = await get('/api/codex');
      cachedJobs = res.jobs || [];
      const first = cachedJobs[0];
      if (first) {
        fallbackJobId = first.id;
        fallbackJobTitle = first.title || '';
        return { ...cx, jobId: first.id, jobTitle: first.title || '', notesCount: (first.counts && first.counts.notes) || 0 };
      }
    } catch { /* offline */ }
    return cx;
  }

  function closeAll() {
    openPanel = null;
    agentPanel.hidden = true;
    ideaPanel.hidden = true;
    agentOrb.classList.remove('open');
    ideaOrb.classList.remove('open');
    agentDict.stop();
    ideaDict.stop();
  }

  function togglePanel(which) {
    if (openPanel === which) { closeAll(); return; }
    closeAll();
    openPanel = which;
    if (which === 'agent') {
      agentPanel.hidden = false;
      agentOrb.classList.add('open');
      placePanel(agentPanel, agentOrbCtl);
      paintAgentCtx();
      requestAnimationFrame(() => agentIn.focus());
    } else {
      ideaPanel.hidden = false;
      ideaOrb.classList.add('open');
      placePanel(ideaPanel, ideaOrbCtl);
      refreshIdeaAnchor();
      requestAnimationFrame(() => ideaIn.focus());
    }
  }

  // ================================================================ FLOAT 1: AGENT NAVIGATOR (Micro Chat Terminal)

  const agentOrb = h('button.sf-orb.sf-orb-go', {
    type: 'button',
    title: 'Sabha Go — ask the agent to take you anywhere (drag to move)',
    'aria-label': 'Open Sabha Go Agent Navigator',
  }, icon('compass', 18));

  const agentCtxPill = h('span.sf-pill');
  const agentLog = h('div.sf-term-log.scroll');
  const agentIn = h('input.sf-in', {
    placeholder: 'Take me to… (file, feature, line, view)',
    autocomplete: 'off',
    onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); sendAgent(); } else if (e.key === 'Escape') closeAll(); },
  });
  const agentMicBtn = h('button.sf-mic', {
    type: 'button',
    title: 'Speak where to go',
    'aria-label': 'Voice search',
    onclick: () => agentDict.start(),
  }, icon('mic', 14));
  const agentSendBtn = h('button.sf-send', {
    type: 'button',
    title: 'Go',
    'aria-label': 'Go',
    onclick: () => sendAgent(),
  }, icon('send', 13));

  const agentPanel = h('section.sf-panel.sf-agent', { hidden: true, role: 'dialog', 'aria-label': 'Sabha Go Agent Terminal' },
    h('div.sf-hd', null,
      h('span.sf-hd-ico.go', null, icon('terminal', 13)),
      h('span.sf-hd-t', null, 'Sabha Go'),
      agentCtxPill,
      h('button.sf-hd-act', { title: 'Clear terminal', onclick: () => { agentMsgs = []; renderAgentLog(); } }, 'Clear'),
      h('button.sf-close', { title: 'Close (Esc)', 'aria-label': 'Close', onclick: () => closeAll() }, icon('x', 14))),
    agentLog,
    h('div.sf-foot-in', null, agentMicBtn, agentIn, agentSendBtn));

  let agentMsgs = [];
  let agentBusy = false;

  const agentDict = createDictation({
    onInterim: (t) => { agentIn.value = t; },
    onFinal: (t) => { agentIn.value = t; sendAgent(t); },
    onState: (s) => {
      agentMicBtn.classList.toggle('live', s === 'listening');
      agentMicBtn.classList.toggle('busy', s === 'transcribing');
      if (s === 'listening') agentIn.placeholder = 'Listening… say where to go';
      else if (s === 'transcribing') agentIn.placeholder = 'Transcribing…';
      else agentIn.placeholder = 'Take me to… (file, feature, line, view)';
    },
    onError: (msg) => toast(msg, { tone: 'coral' }),
  });

  function paintAgentCtx() {
    const cx = activeCodexCtx();
    const m = getMode ? getMode() : '';
    agentCtxPill.textContent = cx.jobTitle ? cx.jobTitle.split(' · ')[0] : (m || 'sabha');
    if (!agentMsgs.length) renderAgentLog();
  }

  function renderAgentLog() {
    clear(agentLog);
    if (!agentMsgs.length) {
      const cx = activeCodexCtx();
      const sugs = cx.jobId
        ? ['Where is codex delete?', 'Open SeeEverything', 'Take me to study.js', 'Go to Research Papers']
        : ['Go to Code Codex', 'Go to Study Papers', 'Open Desk', 'Open Nirmana'];
      agentLog.append(
        h('div.sf-term-empty', null, 'Ask or speak where you want to go — I will jump you straight there.'),
        h('div.sf-sugs', null, sugs.map((s) => h('button.sf-sug', { onclick: () => sendAgent(s) }, s))));
      return;
    }
    for (const m of agentMsgs) {
      if (m.role === 'user') {
        agentLog.append(h('div.sf-t-u', null, h('span.sf-t-prompt', null, '›'), h('span', null, m.text)));
      } else {
        agentLog.append(h('div.sf-t-a', null,
          h('div.sf-t-txt', null, m.text),
          (m.hits && m.hits.length) ? h('div.sf-t-hits', null, m.hits.map((ht) => h('button.sf-hit', {
            title: ht.why || ht.where,
            onclick: () => teleport({ sub_view: m.subView || 'code', file: ht.file, line: ht.line, global_line: ht.global_line, block_id: ht.block_id }),
          }, h('b', null, ht.block_id || 'go'), h('span', null, ht.where || ht.title), ht.title ? h('em', null, ht.title) : null))) : null));
      }
    }
    requestAnimationFrame(() => { agentLog.scrollTop = agentLog.scrollHeight; });
  }

  async function teleport(action) {
    if (!action) return;
    if (action.sabha_mode) {
      nav.go(action.sabha_mode);
      return;
    }
    if (action.study_id) {
      location.hash = `#/council/${encodeURIComponent(action.study_id)}`;
      nav.go('council');
      return;
    }
    if (action.codex_id) {
      nav.openCodex(action.codex_id);
      return;
    }
    if ((getMode && getMode()) !== 'codex') nav.go('codex');
    if (views && views.codex && views.codex.jumpToLocation) {
      await views.codex.jumpToLocation(action);
    }
  }

  function matchGlobalIntent(q) {
    const low = q.toLowerCase().trim();
    const routes = [
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:study|studies|council|research\s+papers?|papers?)\s*$/, 'council', 'Opening Study (Research Papers).'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:code|codex|code\s+codex)\s*$/, 'codex', 'Opening Code Codex.'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:research|deep\s+research)\s*$/, 'research', 'Opening Research.'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?desk\s*$/, 'desk', 'Opening Desk.'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:talk|chat)\s*$/, 'talk', 'Opening Talk.'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:watch|orbit|home)\s*$/, 'watch', 'Opening Watch.'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:nirmana|models?|gpus?)\s*$/, 'nirmana', 'Opening Nirmana (Models & GPUs).'],
      [/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?ira\s*$/, 'ira', 'Opening Ira.'],
    ];
    for (const [rx, modeId, msg] of routes) {
      if (rx.test(low)) return { reply: msg, action: { sabha_mode: modeId } };
    }
    if (/^(?:take\s+me\s+to|go\s+to|open|show)?\s*(?:the\s+)?(?:archive|explorer|sidebar|history)\s*$/.test(low)) {
      nav.openArchive && nav.openArchive();
      return { reply: 'Opening Sabha Explorer.', action: null };
    }
    return null;
  }

  async function sendAgent(forced) {
    const q = (forced != null ? forced : agentIn.value).trim();
    if (!q || agentBusy) return;
    agentIn.value = '';
    agentMsgs.push({ role: 'user', text: q });
    renderAgentLog();

    // 1) Check direct Sabha-wide view jumps
    const g = matchGlobalIntent(q);
    if (g) {
      agentMsgs.push({ role: 'agent', text: g.reply });
      renderAgentLog();
      if (g.action) await teleport(g.action);
      return;
    }

    // 2) Check if user asked to open a specific saved paper
    if (/\bpaper\b/i.test(q) && /\b(open|go\s+to|take\s+me)\b/i.test(q)) {
      try {
        if (!cachedStudies.length) cachedStudies = (await get('/api/studies')).studies || [];
        const needle = q.toLowerCase().replace(/\b(open|go|to|take|me|the|paper|study)\b/g, ' ').trim();
        const hit = needle && cachedStudies.find((s) => (s.title || '').toLowerCase().includes(needle));
        if (hit) {
          agentMsgs.push({ role: 'agent', text: `Opening paper "${hit.title}".` });
          renderAgentLog();
          await teleport({ study_id: hit.id });
          return;
        }
      } catch { /* ignore */ }
    }

    // 3) Navigate inside the active (or latest) Codex codebase via AI Agent
    agentBusy = true;
    agentSendBtn.disabled = true;
    agentMsgs.push({ role: 'agent', text: 'Searching codebase…' });
    renderAgentLog();
    try {
      const cx = await ensureCodexJob();
      if (!cx.jobId) {
        agentMsgs[agentMsgs.length - 1] = { role: 'agent', text: 'No codebase is analyzed yet. Open Code Codex to analyze a repo, or ask me to open Study, Desk, Talk, Watch, or Nirmana.' };
        renderAgentLog();
        return;
      }
      const res = await post(`/api/codex/${enc(cx.jobId)}/navigate`, { q, current_file: cx.file || '' });
      agentMsgs[agentMsgs.length - 1] = {
        role: 'agent',
        text: res.reply || 'Done.',
        hits: res.hits || [],
        subView: (res.action && res.action.sub_view) || 'code',
      };
      renderAgentLog();
      if (res.action) {
        await teleport(res.action);
      }
    } catch (e) {
      agentMsgs[agentMsgs.length - 1] = { role: 'agent', text: (e && e.message) || 'Could not search right now.' };
      renderAgentLog();
    } finally {
      agentBusy = false;
      agentSendBtn.disabled = false;
    }
  }

  // ================================================================ FLOAT 2: IDEA SCRIBE (Talk + Type Assistant)

  const ideaBadge = h('span.sf-badge', { hidden: true }, '0');
  const ideaOrb = h('button.sf-orb.sf-orb-idea', {
    type: 'button',
    title: 'Idea Scribe — talk or type your ideas straight into the codebase (drag to move)',
    'aria-label': 'Open Idea Scribe Assistant',
  }, icon('bulb', 18), ideaBadge);

  let ideaAnchorMode = 'spot'; // spot | file | codebase
  let ideaKind = 'auto';       // auto | idea | change | bug | question
  let ideaPolish = LS('sabha.float.polish') !== false;
  let ideaSessionLog = [];
  let ideaBusy = false;
  let latestCtx = activeCodexCtx();

  const ideaLocPill = h('div.sf-loc-pill');
  const ideaFeed = h('div.sf-idea-feed.scroll');
  const ideaIn = h('textarea.sf-ta', {
    rows: 2,
    placeholder: 'Tell or type your idea… I will save it right at this spot.',
    onkeydown: (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendIdea(); }
      else if (e.key === 'Escape') closeAll();
    },
  });
  const ideaMicBtn = h('button.sf-mic', {
    type: 'button',
    title: 'Talk your idea (tap to speak)',
    'aria-label': 'Dictate idea',
    onclick: () => ideaDict.start(),
  }, icon('mic', 14));
  const ideaSendBtn = h('button.sf-send.idea', {
    type: 'button',
    title: 'Save idea',
    'aria-label': 'Save idea',
    onclick: () => sendIdea(),
  }, icon('send', 13));

  const polishBtn = h('button', {
    type: 'button',
    class: 'sf-chip' + (ideaPolish ? ' on' : ''),
    title: 'Let AI clean spoken thoughts into crisp notes without losing details',
    onclick: () => {
      ideaPolish = !ideaPolish;
      LS('sabha.float.polish', ideaPolish);
      polishBtn.classList.toggle('on', ideaPolish);
      polishBtn.textContent = ideaPolish ? 'AI clean: on' : 'AI clean: off';
    },
  }, ideaPolish ? 'AI clean: on' : 'AI clean: off');

  const anchorRow = h('div.sf-row');
  const kindRow = h('div.sf-row');

  const ideaPanel = h('section.sf-panel.sf-idea', { hidden: true, role: 'dialog', 'aria-label': 'Idea Scribe Assistant' },
    h('div.sf-hd', null,
      h('span.sf-hd-ico.idea', null, icon('bulb', 13)),
      h('span.sf-hd-t', null, 'Idea Scribe'),
      polishBtn,
      h('button.sf-close', { title: 'Close (Esc)', 'aria-label': 'Close', onclick: () => closeAll() }, icon('x', 14))),
    ideaLocPill,
    anchorRow,
    kindRow,
    ideaFeed,
    h('div.sf-foot-in.tall', null, ideaMicBtn, ideaIn, ideaSendBtn),
    h('div.sf-idea-bar', null,
      h('button.sf-bar-b', { onclick: () => copyFrontierDoc() }, icon('copy', 12), 'Copy Frontier Doc'),
      h('button.sf-bar-b', {
        onclick: async () => {
          const cx = await ensureCodexJob();
          if (!cx.jobId) { toast('Open a codebase first', { tone: 'coral' }); return; }
          closeAll();
          await teleport({ sub_view: 'ideas' });
        },
      }, 'All Ideas →')));

  const ideaDict = createDictation({
    onInterim: (t) => { ideaIn.value = t; },
    onFinal: (t) => { ideaIn.value = t; sendIdea(t); },
    onState: (s) => {
      ideaMicBtn.classList.toggle('live', s === 'listening');
      ideaMicBtn.classList.toggle('busy', s === 'transcribing');
      if (s === 'listening') ideaIn.placeholder = 'Listening… speak your idea freely';
      else if (s === 'transcribing') ideaIn.placeholder = 'Transcribing voice…';
      else ideaIn.placeholder = 'Tell or type your idea… I will save it right at this spot.';
    },
    onError: (msg) => toast(msg, { tone: 'coral' }),
  });

  function updateIdeaBadge(n) {
    const cnt = Number(n || 0);
    ideaBadge.textContent = cnt > 99 ? '99+' : String(cnt);
    ideaBadge.hidden = cnt <= 0;
  }

  function paintAnchorControls() {
    clear(anchorRow);
    const opts = [['spot', 'This spot'], ['file', 'This file'], ['codebase', 'Whole repo']];
    anchorRow.append(h('span.sf-lbl', null, 'Anchor'), ...opts.map(([k, lbl]) => h('button', {
      type: 'button',
      class: 'sf-chip' + (ideaAnchorMode === k ? ' on' : ''),
      onclick: () => { ideaAnchorMode = k; paintAnchorControls(); paintLocPill(); },
    }, lbl)));

    clear(kindRow);
    const kinds = [['auto', 'Auto'], ['idea', 'Idea'], ['change', 'Change'], ['bug', 'Bug'], ['question', 'Question']];
    kindRow.append(h('span.sf-lbl', null, 'Tag'), ...kinds.map(([k, lbl]) => h('button', {
      type: 'button',
      class: 'sf-chip' + (ideaKind === k ? ' on k-' + k : ''),
      onclick: () => { ideaKind = k; paintAnchorControls(); },
    }, lbl)));
  }

  function paintLocPill() {
    const cx = latestCtx || activeCodexCtx();
    if (!cx.jobId) {
      ideaLocPill.textContent = 'No codebase selected yet — open one in Code Codex';
      return;
    }
    const repoName = (cx.jobTitle || 'Codebase').split(' · ')[0];
    if (ideaAnchorMode === 'codebase' || !cx.file) {
      ideaLocPill.textContent = `Codebase: ${repoName}`;
    } else if (ideaAnchorMode === 'file') {
      ideaLocPill.textContent = `File: ${cx.file}`;
    } else {
      const parts = [cx.file];
      if (cx.blockId) parts.push(`${cx.blockId}${cx.blockTitle ? ' ' + cx.blockTitle : ''}`);
      if (cx.lineStart != null) parts.push(`L${cx.lineStart}`);
      ideaLocPill.textContent = parts.join(' · ');
    }
  }

  async function refreshIdeaAnchor() {
    latestCtx = await ensureCodexJob();
    updateIdeaBadge(latestCtx.notesCount);
    paintAnchorControls();
    paintLocPill();
    renderIdeaFeed();
  }

  function renderIdeaFeed() {
    clear(ideaFeed);
    if (!ideaSessionLog.length) {
      ideaFeed.append(h('div.sf-term-empty', null,
        'Tap the mic and talk, or type below. I will save every idea with its exact file & line so you can export one Marked Doc to a frontier model.'));
      return;
    }
    for (const item of ideaSessionLog) {
      const n = item.note;
      const where = [n.file, n.line_start != null ? `L${n.line_start}` : '', n.block_id].filter(Boolean).join(' · ') || 'Codebase';
      ideaFeed.append(h('div', { class: 'sf-i-item k-' + (n.kind || 'idea') },
        h('div.sf-i-top', null,
          h('span', { class: 'sf-ik ' + (n.kind || 'idea') }, (n.kind || 'idea').toUpperCase()),
          h('span.sf-i-where', null, where),
          h('button.sf-i-del', {
            title: 'Remove idea',
            onclick: async () => {
              try {
                await del(`/api/codex/${enc(item.jobId)}/notes/${enc(n.id)}`);
                ideaSessionLog = ideaSessionLog.filter((x) => x.note.id !== n.id);
                renderIdeaFeed();
                if (views && views.codex && views.codex.refreshActiveJob) await views.codex.refreshActiveJob();
                updateIdeaBadge(Math.max(0, (activeCodexCtx().notesCount || 0)));
              } catch (e) { toast('Could not delete', { sub: e.message, tone: 'coral' }); }
            },
          }, icon('x', 12))),
        h('div.sf-i-txt', null, n.text),
        item.reply ? h('div.sf-i-rep', null, item.reply) : null));
    }
    requestAnimationFrame(() => { ideaFeed.scrollTop = ideaFeed.scrollHeight; });
  }

  async function sendIdea(forced) {
    const raw = (forced != null ? forced : ideaIn.value).trim();
    if (!raw || ideaBusy) return;
    ideaBusy = true;
    ideaSendBtn.disabled = true;
    const cx = await ensureCodexJob();
    if (!cx.jobId) {
      toast('Analyze or open a codebase first', { tone: 'coral' });
      ideaBusy = false;
      ideaSendBtn.disabled = false;
      return;
    }
    ideaIn.value = '';
    const payload = {
      raw,
      polish: ideaPolish,
      kind: ideaKind === 'auto' ? '' : ideaKind,
    };
    if (ideaAnchorMode === 'codebase' || !cx.file) {
      payload.scope = 'codebase';
    } else if (ideaAnchorMode === 'file') {
      payload.scope = 'file';
      payload.file = cx.file;
    } else {
      payload.file = cx.file;
      if (cx.globalLine != null) {
        payload.scope = 'line';
        payload.global_line = cx.globalLine;
        payload.line_start = cx.lineStart;
        payload.line_end = cx.lineStart;
        payload.block_id = cx.blockId || '';
      } else if (cx.blockId) {
        payload.scope = 'block';
        payload.block_id = cx.blockId;
      } else {
        payload.scope = 'file';
      }
    }
    try {
      const res = await post(`/api/codex/${enc(cx.jobId)}/idea-assist`, payload);
      ideaSessionLog.push({ jobId: cx.jobId, note: res.note, reply: res.assistant_reply });
      updateIdeaBadge(res.total_notes);
      renderIdeaFeed();
      toast(res.assistant_reply || 'Idea saved');
      if (views && views.codex && views.codex.refreshActiveJob) views.codex.refreshActiveJob();
    } catch (e) {
      ideaIn.value = raw;
      toast('Could not save idea', { sub: (e && e.message) || String(e), tone: 'coral' });
    } finally {
      ideaBusy = false;
      ideaSendBtn.disabled = false;
    }
  }

  async function copyFrontierDoc() {
    const cx = await ensureCodexJob();
    if (!cx.jobId) { toast('Open a codebase first', { tone: 'coral' }); return; }
    try {
      const tok = getToken();
      const r = await fetch(`/api/codex/${enc(cx.jobId)}/ideas.md`, { headers: tok ? { Authorization: `Bearer ${tok}`, 'X-Sabha-Token': tok } : {} });
      const txt = await r.text();
      if (!r.ok) throw new Error(txt || 'Export failed');
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(txt);
      } else {
        const ta = h('textarea', { style: { position: 'fixed', left: '-9999px' } });
        ta.value = txt; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
      }
      toast('Copied Marked Doc for Frontier AI');
    } catch (e) { toast('Could not copy', { sub: e.message, tone: 'coral' }); }
  }

  // Mount orbs & panels
  root.append(ideaOrb, agentOrb, ideaPanel, agentPanel);

  // Non-intrusive default edge placements:
  //   Phone: right edge stacked neatly just above the bottom tabbar (clear of code & tabbar)
  //   Desktop: right edge vertically centered (clear of topbar, bottom-right Study window & SeeEverything minimap)
  const agentOrbCtl = makeMovableOrb(agentOrb, 'sabha.float.pos.go', (b) => (
    isPhone()
      ? { left: b.maxX, top: b.maxY }
      : { left: b.maxX, top: Math.round(innerHeight * 0.5 + 4) }
  ), () => togglePanel('agent'));

  const ideaOrbCtl = makeMovableOrb(ideaOrb, 'sabha.float.pos.idea', (b) => (
    isPhone()
      ? { left: b.maxX, top: b.maxY - b.sz - 8 }
      : { left: b.maxX, top: Math.round(innerHeight * 0.5 - b.sz - 6) }
  ), () => togglePanel('idea'));

  // Keep badge & live context fresh subtly without overhead (never run while typing)
  setInterval(() => {
    const ae = document.activeElement;
    if (ae && /^(TEXTAREA|INPUT)$/.test(ae.tagName)) return;
    const cx = activeCodexCtx();
    if (cx.jobId) updateIdeaBadge(cx.notesCount);
    if (openPanel === 'idea') { latestCtx = cx; paintLocPill(); }
  }, 3000);

  // Close on Escape
  addEventListener('keydown', (e) => { if (e.key === 'Escape' && openPanel) closeAll(); });

  return {
    el: root,
    closeAll,
    openAgent: () => togglePanel('agent'),
    openIdea: () => togglePanel('idea'),
  };
}
