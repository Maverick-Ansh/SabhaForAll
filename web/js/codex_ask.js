// Movable, resizable, multi-window fast streaming AI Doubt Chat for Code Codex.
// - Clicking the AI button again (or '+' in any window header) opens another independent
//   floating window so you can keep reading Window 1 while asking more doubts in Window 2+.
// - While streaming, keeps the visual pinned at the TOP of the new answer instead of
//   force-scrolling to the bottom.

import { h, icon, clear } from './dom.js';
import { enc, getToken } from './api.js';
import { md, renderInto } from './md.js';
import { toast } from './notify.js';

const RECT_KEY = 'sabha.codex.ask.rect';
const THINK_KEY = 'sabha.codex.ask.think';
const MIN_W = 320;
const MIN_H = 330;
const MAX_WINDOWS = 6;

function lsGet(k) {
  try { return JSON.parse(localStorage.getItem(k) || 'null'); } catch { return null; }
}
function lsSet(k, v) {
  try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ }
}
function ssGet(k) {
  try { return JSON.parse(sessionStorage.getItem(k) || 'null'); } catch { return null; }
}
function ssSet(k, v) {
  try { sessionStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ }
}

const isPhone = () => matchMedia('(max-width: 720px)').matches;

export function createCodexDoubtWindow({ onSaveAsIdea } = {}) {
  const instances = [];
  let topZ = 94;
  let winSeq = 0;

  function focusInstance(inst) {
    topZ += 1;
    inst.setZ(topZ);
    for (const other of instances) {
      other.setFocused(other === inst);
    }
  }

  function removeInstance(inst) {
    const idx = instances.indexOf(inst);
    if (idx >= 0) instances.splice(idx, 1);
    if (instances.length) focusInstance(instances[instances.length - 1]);
  }

  function spawnWindow({ jobId: initJobId, jobTitle: initJobTitle, anchor: initAnchor, triggerEl, freshThread = false, cascadeIndex = 0 }) {
    const id = ++winSeq;
    let open = false;
    let expanded = false;
    let prevRect = null;
    let jobId = initJobId || null;
    let jobTitle = initJobTitle || '';
    let anchor = null;
    let scopeOverride = 'here';
    let deepThink = lsGet(THINK_KEY) === true;
    let messages = [];
    let streaming = false;
    let abortCtrl = null;
    let rect = null;
    const isolatedThread = !!freshThread;

    const win = h('section.cx-ask-win', {
      hidden: true,
      role: 'dialog',
      'aria-label': `Sabha AI Doubt Chat #${id}`,
    });

    const titleMain = h('span.cx-ask-title', null, id > 1 ? `Ask Doubt #${id}` : 'Ask Doubt');
    const titleSub = h('span.cx-ask-model', null, '');

    const thinkBtn = h('button', {
      type: 'button',
      class: 'cx-ask-pill-btn' + (deepThink ? ' on' : ''),
      title: deepThink ? 'Deep thinking ON (slower, shows reasoning)' : 'Fast mode (instant streaming answers)',
      onclick: (e) => {
        e.stopPropagation();
        deepThink = !deepThink;
        lsSet(THINK_KEY, deepThink);
        thinkBtn.classList.toggle('on', deepThink);
        thinkBtn.textContent = deepThink ? 'Deep' : 'Fast';
        thinkBtn.title = deepThink ? 'Deep thinking ON (slower, shows reasoning)' : 'Fast mode (instant streaming answers)';
      },
    }, deepThink ? 'Deep' : 'Fast');

    const newWinBtn = h('button.cx-ask-ic-btn.cx-ask-new-btn', {
      type: 'button',
      title: 'Open another Ask Doubt window (read this one while asking more doubts)',
      'aria-label': 'New Ask Doubt window',
      onclick: (e) => {
        e.stopPropagation();
        openFor({
          jobId,
          jobTitle,
          anchor: anchor ? { ...anchor, selection: '' } : null,
          triggerEl: win,
          forceNew: true,
        });
      },
    }, icon('plus', 13));

    const clearBtn = h('button.cx-ask-pill-btn', {
      type: 'button',
      title: 'Clear this doubt chat & start fresh',
      'aria-label': 'Clear chat',
      onclick: (e) => {
        e.stopPropagation();
        stopStream();
        messages = [];
        saveHistory();
        renderMessages({ scrollMode: 'top' });
        inputTa.focus();
      },
    }, 'Clear');

    const expandBtn = h('button.cx-ask-ic-btn', {
      type: 'button',
      title: 'Expand / compact window',
      'aria-label': 'Toggle size',
      onclick: (e) => { e.stopPropagation(); toggleExpand(); },
    }, icon('expand', 13));

    const closeBtn = h('button.cx-ask-ic-btn', {
      type: 'button',
      title: 'Close (Esc)',
      'aria-label': 'Close doubt window',
      onclick: (e) => { e.stopPropagation(); close(); },
    }, icon('x', 14));

    const header = h('div.cx-ask-hd', null,
      h('span.cx-ask-ico', null, icon('ai', 14)),
      h('div.cx-ask-hd-t', null, titleMain, titleSub),
      thinkBtn,
      clearBtn,
      newWinBtn,
      expandBtn,
      closeBtn);

    // Context strip
    const ctxLabel = h('span.cx-ask-ctx-lbl', null, '');
    const scopeBtn = h('button.cx-ask-scope-btn', {
      type: 'button',
      title: 'Switch between this section and whole codebase context',
      onclick: () => {
        stopStream();
        scopeOverride = scopeOverride === 'here' ? 'codebase' : 'here';
        if (!isolatedThread) loadHistory();
        paintContextBar();
        renderMessages({ scrollMode: 'latest-top' });
      },
    }, 'This spot');
    const ctxBar = h('div.cx-ask-ctx', null,
      h('span.cx-ask-ctx-dot'),
      ctxLabel,
      scopeBtn);

    // Optional highlighted selection chip
    const selTextEl = h('span.cx-ask-sel-txt');
    const selBar = h('div.cx-ask-sel', { hidden: true },
      h('span.cx-ask-sel-tag', null, 'Selected'),
      selTextEl,
      h('button.cx-ask-sel-x', {
        type: 'button',
        title: 'Clear selected snippet',
        onclick: () => {
          if (anchor) anchor.selection = '';
          paintContextBar();
        },
      }, icon('x', 11)));

    // Scrollable message feed
    const feed = h('div.cx-ask-feed.scroll');

    // Composer
    const inputTa = h('textarea.cx-ask-in', {
      rows: 1,
      placeholder: 'Ask any doubt about this code, concept, or formula…',
      spellcheck: 'false',
    });
    const sendBtn = h('button.cx-ask-send', {
      type: 'button',
      title: 'Send (Enter)',
      'aria-label': 'Send doubt',
      onclick: () => { if (streaming) stopStream(); else send(); },
    }, icon('send', 14));

    function fitInput() {
      inputTa.style.height = 'auto';
      const sh = inputTa.scrollHeight;
      if (sh) inputTa.style.height = Math.min(120, Math.max(36, sh)) + 'px';
    }
    inputTa.addEventListener('input', fitInput);
    inputTa.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        if (streaming) stopStream();
        else close();
        return;
      }
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        e.stopPropagation();
        if (!streaming) send();
        return;
      }
      if (!e.ctrlKey && !e.metaKey && !e.altKey) {
        e.stopPropagation();
      }
    });

    const foot = h('div.cx-ask-foot', null, inputTa, sendBtn);

    const handles = ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw'].map((dir) =>
      h('div', { class: `cx-ask-rz cx-ask-rz-${dir}`, 'data-dir': dir, 'aria-hidden': 'true' }),
    );
    const cornerGrip = h('div.cx-ask-grip', { 'data-dir': 'se', title: 'Drag to resize', 'aria-hidden': 'true' });

    win.append(header, ctxBar, selBar, feed, foot, cornerGrip, ...handles);
    document.body.appendChild(win);

    // Bring window to front on any click/focus inside
    win.addEventListener('pointerdown', () => focusInstance(api), true);
    win.addEventListener('focusin', () => focusInstance(api), true);

    // ---------------------------------------------------------------- geometry

    function clampRect(r) {
      const pad = 10;
      const maxW = Math.max(MIN_W, innerWidth - pad * 2);
      const maxH = Math.max(MIN_H, innerHeight - 66);
      const width = Math.max(MIN_W, Math.min(maxW, Math.round(r.width)));
      const height = Math.max(MIN_H, Math.min(maxH, Math.round(r.height)));
      const left = Math.max(pad, Math.min(innerWidth - width - pad, Math.round(r.left)));
      const top = Math.max(54, Math.min(innerHeight - height - pad, Math.round(r.top)));
      return { left, top, width, height };
    }

    function applyRect(r, persist = false) {
      if (isPhone()) {
        win.style.left = '';
        win.style.top = '';
        win.style.width = '';
        win.style.height = '';
        return;
      }
      rect = clampRect(r);
      win.style.left = rect.left + 'px';
      win.style.top = rect.top + 'px';
      win.style.width = rect.width + 'px';
      win.style.height = rect.height + 'px';
      if (persist) lsSet(RECT_KEY, rect);
    }

    function defaultRect(trigEl, cIdx) {
      const saved = lsGet(RECT_KEY);
      const width = (saved && typeof saved.width === 'number')
        ? saved.width
        : Math.min(430, Math.max(360, Math.round(innerWidth * 0.32)));
      const height = (saved && typeof saved.height === 'number')
        ? saved.height
        : Math.min(540, Math.max(400, Math.round(innerHeight * 0.62)));

      if (cIdx > 0 && instances.length > 0) {
        // Place side-by-side if room allows so user can read Window 1 while asking in Window 2!
        const prev = instances[instances.length - 1].getRect();
        if (prev) {
          const tryLeft = prev.left - width - 16;
          const tryRight = prev.left + prev.width + 16;
          if (tryLeft >= 12) {
            return clampRect({ left: tryLeft, top: prev.top, width, height });
          }
          if (tryRight + width <= innerWidth - 12) {
            return clampRect({ left: tryRight, top: prev.top, width, height });
          }
          const shift = 28 * ((cIdx % 5) || 1);
          return clampRect({ left: prev.left + shift, top: prev.top + shift, width, height });
        }
      }

      if (saved && typeof saved.left === 'number' && typeof saved.top === 'number' && cIdx === 0) {
        return clampRect(saved);
      }

      let left = innerWidth - width - 22;
      let top = Math.max(68, Math.round((innerHeight - height) * 0.35));
      if (trigEl && trigEl.getBoundingClientRect) {
        const tr = trigEl.getBoundingClientRect();
        left = Math.min(innerWidth - width - 18, Math.max(18, tr.left + 320));
        if (left + width > innerWidth - 14) left = innerWidth - width - 20;
        top = Math.max(62, Math.min(innerHeight - height - 16, tr.top - 12));
      }
      return clampRect({ left, top, width, height });
    }

    function toggleExpand() {
      if (isPhone()) return;
      if (!expanded) {
        prevRect = rect ? { ...rect } : defaultRect(null, 0);
        expanded = true;
        const w = Math.min(720, innerWidth - 40);
        const hgt = Math.min(760, innerHeight - 86);
        applyRect({ left: Math.round((innerWidth - w) / 2), top: 60, width: w, height: hgt }, false);
        clear(expandBtn);
        expandBtn.appendChild(icon('shrink', 13));
      } else {
        expanded = false;
        applyRect(prevRect || defaultRect(null, 0), false);
        clear(expandBtn);
        expandBtn.appendChild(icon('expand', 13));
      }
    }

    let dragState = null;
    header.addEventListener('pointerdown', (e) => {
      if (isPhone()) return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      if (e.target.closest('button')) return;
      const r = win.getBoundingClientRect();
      dragState = { pid: e.pointerId, sx: e.clientX, sy: e.clientY, origL: r.left, origT: r.top, w: r.width, h: r.height };
      header.setPointerCapture(e.pointerId);
      win.classList.add('dragging');
    });
    header.addEventListener('pointermove', (e) => {
      if (!dragState || e.pointerId !== dragState.pid) return;
      applyRect({
        left: dragState.origL + (e.clientX - dragState.sx),
        top: dragState.origT + (e.clientY - dragState.sy),
        width: dragState.w,
        height: dragState.h,
      }, false);
    });
    function endDrag(e) {
      if (!dragState || e.pointerId !== dragState.pid) return;
      try { header.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
      dragState = null;
      win.classList.remove('dragging');
      if (rect && !expanded) lsSet(RECT_KEY, rect);
    }
    header.addEventListener('pointerup', endDrag);
    header.addEventListener('pointercancel', endDrag);

    let rzState = null;
    function startResize(e) {
      if (isPhone()) return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      const dir = e.currentTarget.dataset.dir;
      if (!dir) return;
      e.preventDefault();
      e.stopPropagation();
      const r = win.getBoundingClientRect();
      rzState = { el: e.currentTarget, pid: e.pointerId, dir, sx: e.clientX, sy: e.clientY, left: r.left, top: r.top, width: r.width, height: r.height };
      e.currentTarget.setPointerCapture(e.pointerId);
      win.classList.add('resizing');
      expanded = false;
    }
    function moveResize(e) {
      if (!rzState || e.pointerId !== rzState.pid) return;
      const dx = e.clientX - rzState.sx;
      const dy = e.clientY - rzState.sy;
      let { left, top, width, height } = rzState;
      const d = rzState.dir;
      if (d.includes('e')) width = Math.max(MIN_W, width + dx);
      if (d.includes('s')) height = Math.max(MIN_H, height + dy);
      if (d.includes('w')) {
        const nw = Math.max(MIN_W, width - dx);
        left = left + (width - nw);
        width = nw;
      }
      if (d.includes('n')) {
        const nh = Math.max(MIN_H, height - dy);
        top = top + (height - nh);
        height = nh;
      }
      applyRect({ left, top, width, height }, false);
    }
    function endResize(e) {
      if (!rzState || e.pointerId !== rzState.pid) return;
      try { rzState.el.releasePointerCapture(e.pointerId); } catch { /* ignore */ }
      rzState = null;
      win.classList.remove('resizing');
      if (rect) lsSet(RECT_KEY, rect);
    }
    for (const elH of [...handles, cornerGrip]) {
      elH.addEventListener('pointerdown', startResize);
      elH.addEventListener('pointermove', moveResize);
      elH.addEventListener('pointerup', endResize);
      elH.addEventListener('pointercancel', endResize);
    }

    const onWinResize = () => {
      if (open && rect && !isPhone()) applyRect(rect, false);
    };
    addEventListener('resize', onWinResize);

    // ---------------------------------------------------------------- history & context

    function anchorKeyOf(a, scope) {
      if (scope === 'codebase' || !a) return 'codebase';
      if (a.block_id) return `blk:${a.block_id}`;
      if (a.cell_index != null) return `cell:${a.cell_index}`;
      if (a.file) return `file:${a.file}`;
      return 'codebase';
    }
    function histKey() {
      if (!jobId || isolatedThread) return '';
      return `sabha.codex.ask.hist.${jobId}.${anchorKeyOf(anchor, scopeOverride)}`;
    }
    function saveHistory() {
      const k = histKey();
      if (!k) return;
      const trimmed = messages.filter((m) => !m.streaming && m.role !== 'context').slice(-16);
      ssSet(k, trimmed);
    }
    function loadHistory() {
      const k = histKey();
      const saved = k ? ssGet(k) : null;
      messages = Array.isArray(saved) ? saved : [];
    }

    function paintContextBar() {
      const isGlobal = scopeOverride === 'codebase' || !anchor;
      ctxLabel.textContent = isGlobal
        ? `Whole codebase · ${jobTitle || ''}`.replace(/ · $/, '')
        : (anchor.label || anchor.block_id || anchor.file || 'This section');
      scopeBtn.textContent = isGlobal ? 'Whole codebase' : 'This spot';
      scopeBtn.classList.toggle('global', isGlobal);
      const sel = anchor && anchor.selection ? anchor.selection.trim() : '';
      if (sel) {
        selBar.hidden = false;
        selTextEl.textContent = sel.length > 90 ? sel.slice(0, 90) + '…' : sel;
      } else {
        selBar.hidden = true;
      }
    }

    function starterChips() {
      if (anchor && anchor.selection) {
        return [
          'Explain this highlighted part simply',
          'Why is this written this way?',
          'What concept or math is behind this?',
        ];
      }
      if (anchor && anchor.block_id) {
        return [
          'Explain this block simply',
          'Walk me through step by step',
          'Why is it designed this way?',
          'What concepts or math are used here?',
        ];
      }
      return [
        'Summarize what this section does',
        'Explain the key concepts here',
        'How does this connect to the rest?',
        'Walk through the tricky lines',
      ];
    }

    function syncSendBtn() {
      clear(sendBtn);
      if (streaming) {
        sendBtn.appendChild(icon('stop', 13));
        sendBtn.classList.add('stop');
        sendBtn.title = 'Stop generating (Esc)';
      } else {
        sendBtn.appendChild(icon('send', 14));
        sendBtn.classList.remove('stop');
        sendBtn.title = 'Send (Enter)';
      }
    }

    function buildActionsEl(m) {
      if (m.streaming || !m.text) return null;
      return h('div.cx-ask-acts', null,
        h('button.cx-ask-act', {
          type: 'button',
          title: 'Copy answer',
          onclick: async () => {
            try {
              await navigator.clipboard.writeText(m.text);
              toast('Copied answer');
            } catch { toast('Could not copy', { tone: 'coral' }); }
          },
        }, icon('copy', 11), 'Copy'),
        onSaveAsIdea ? h('button.cx-ask-act', {
          type: 'button',
          title: 'Save this explanation as a note on this spot',
          onclick: () => onSaveAsIdea({ text: m.text, anchor: m.anchor || anchor }),
        }, icon('bulb', 11), 'Save as note') : null,
        m.model ? h('span.cx-ask-mtag', null, m.model) : null);
    }

    // scrollMode: 'top' | 'latest-top' | 'preserve'
    function renderMessages({ scrollMode = 'latest-top' } = {}) {
      const prevScroll = feed.scrollTop;
      clear(feed);
      if (!messages.length) {
        feed.append(
          h('div.cx-ask-empty', null,
            h('div.cx-ask-empty-ico', null, icon('ai', 18)),
            h('div.cx-ask-empty-t', null, 'Ask any doubt here'),
            h('div.cx-ask-empty-s', null, 'Grounded in this exact code, block links & concepts — fast streaming answers.'),
            h('div.cx-ask-chips', null, starterChips().map((c) =>
              h('button.cx-ask-chip', { type: 'button', onclick: () => send(c) }, c)))),
        );
        feed.scrollTop = 0;
        return;
      }

      let lastUserEl = null;
      let lastAiWrap = null;
      for (const m of messages) {
        if (m.role === 'context') {
          feed.appendChild(h('div.cx-ask-ctx-div', null, h('span', null, `Context → ${m.text}`)));
          continue;
        }
        if (m.role === 'user') {
          const uEl = h('div.cx-ask-msg.user', null,
            m.selection ? h('div.cx-ask-quote', null, m.selection.length > 140 ? m.selection.slice(0, 140) + '…' : m.selection) : null,
            h('div.cx-ask-bubble.user', null, m.text));
          lastUserEl = uEl;
          feed.appendChild(uEl);
          continue;
        }
        const bodyEl = m.streaming && !m.text
          ? h('div.cx-ask-bubble.ai.md', null, h('span.cx-ask-typing', null, h('i'), h('i'), h('i')))
          : md(m.text || '', 'cx-ask-bubble ai');
        m._bodyEl = bodyEl;

        let thinkEl = null;
        if (m.thinking) {
          const pre = h('div.cx-ask-think-body', { hidden: !m._thinkOpen }, m.thinking);
          const btn = h('button.cx-ask-think-t', {
            type: 'button',
            onclick: () => {
              m._thinkOpen = !m._thinkOpen;
              pre.hidden = !m._thinkOpen;
              btn.textContent = m._thinkOpen ? '▾ Reasoning' : '▸ Reasoning';
            },
          }, m._thinkOpen ? '▾ Reasoning' : '▸ Reasoning');
          thinkEl = h('div.cx-ask-think', null, btn, pre);
        }

        const acts = buildActionsEl(m);
        const wrap = h('div.cx-ask-msg.ai', null, thinkEl, bodyEl, acts);
        m._wrapEl = wrap;
        lastAiWrap = wrap;
        feed.appendChild(wrap);
      }

      requestAnimationFrame(() => {
        if (scrollMode === 'preserve') {
          feed.scrollTop = prevScroll;
        } else if (scrollMode === 'top') {
          feed.scrollTop = 0;
        } else if (scrollMode === 'latest-top') {
          // Pin the TOP of the latest Q&A turn right at the top of the feed (never push start of answer off-screen!)
          const target = lastUserEl || lastAiWrap;
          if (target) {
            const topY = Math.max(0, target.offsetTop - 8);
            feed.scrollTop = topY;
          } else {
            feed.scrollTop = 0;
          }
        }
      });
    }

    // ---------------------------------------------------------------- streaming request

    function stopStream() {
      if (abortCtrl) {
        try { abortCtrl.abort(); } catch { /* ignore */ }
        abortCtrl = null;
      }
      streaming = false;
      syncSendBtn();
    }

    async function send(forced) {
      const q = (forced != null ? forced : inputTa.value).trim();
      if (!q || streaming || !jobId) return;
      if (forced == null) {
        inputTa.value = '';
        fitInput();
      }

      const usedSel = anchor && anchor.selection ? anchor.selection.trim() : '';
      const histPayload = messages
        .filter((m) => (m.role === 'user' || m.role === 'assistant') && m.text)
        .slice(-6)
        .map((m) => ({ role: m.role, content: m.text }));

      messages.push({ role: 'user', text: q, selection: usedSel });
      const aiMsg = {
        role: 'assistant',
        text: '',
        thinking: '',
        streaming: true,
        anchor: anchor ? { ...anchor } : null,
      };
      messages.push(aiMsg);
      if (anchor && anchor.selection) {
        anchor.selection = '';
        paintContextBar();
      }

      streaming = true;
      syncSendBtn();
      // Pin the visual at the TOP of the new turn (question + start of answer) and KEEP it there while streaming!
      renderMessages({ scrollMode: 'latest-top' });

      abortCtrl = new AbortController();
      const payload = {
        question: q,
        scope: scopeOverride === 'codebase' ? 'codebase' : (anchor && anchor.scope) || 'cell',
        cell_index: anchor && anchor.cell_index != null ? anchor.cell_index : null,
        block_id: (anchor && anchor.block_id) || '',
        file: (anchor && anchor.file) || '',
        selection: usedSel,
        history: histPayload,
        think: deepThink,
        stream: true,
      };

      const headers = { 'Content-Type': 'application/json', Accept: 'text/event-stream' };
      const tok = getToken();
      if (tok) {
        headers.Authorization = `Bearer ${tok}`;
        headers['X-Sabha-Token'] = tok;
      }

      let paintRaf = 0;
      const schedulePaint = () => {
        if (paintRaf) return;
        paintRaf = requestAnimationFrame(() => {
          paintRaf = 0;
          if (aiMsg._bodyEl && aiMsg._bodyEl.isConnected) {
            // Preserve the user's current scroll position (anchored at top of answer) — never force-scroll to bottom!
            const keepTop = feed.scrollTop;
            renderInto(aiMsg._bodyEl, aiMsg.text || '…');
            if (Math.abs(feed.scrollTop - keepTop) > 2) feed.scrollTop = keepTop;
          }
        });
      };

      try {
        const res = await fetch(`/api/codex/${enc(jobId)}/ask`, {
          method: 'POST',
          headers,
          body: JSON.stringify(payload),
          signal: abortCtrl.signal,
        });
        if (!res.ok) {
          const errTxt = await res.text().catch(() => '');
          let msg = `Request failed (${res.status})`;
          try { const j = JSON.parse(errTxt); if (j && j.error) msg = j.error; } catch { /* ignore */ }
          throw new Error(msg);
        }
        const ctype = (res.headers.get('Content-Type') || '').toLowerCase();
        if (ctype.includes('application/json') || !res.body) {
          const data = await res.json();
          aiMsg.text = data.answer || '';
          aiMsg.thinking = data.thinking || '';
          aiMsg.model = data.model || '';
        } else {
          const reader = res.body.getReader();
          const dec = new TextDecoder();
          let buf = '';
          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += dec.decode(value, { stream: true });
            let idx;
            while ((idx = buf.indexOf('\n\n')) >= 0) {
              const rawEv = buf.slice(0, idx);
              buf = buf.slice(idx + 2);
              for (const line of rawEv.split('\n')) {
                if (!line.startsWith('data:')) continue;
                const raw = line.slice(5).trim();
                if (!raw) continue;
                let ev;
                try { ev = JSON.parse(raw); } catch { continue; }
                if (ev.type === 'text' && ev.delta) {
                  aiMsg.text += ev.delta;
                  schedulePaint();
                } else if (ev.type === 'thinking' && ev.delta) {
                  aiMsg.thinking += ev.delta;
                } else if (ev.type === 'done') {
                  if (ev.answer) aiMsg.text = ev.answer;
                  if (ev.thinking) aiMsg.thinking = ev.thinking;
                  if (ev.model) {
                    aiMsg.model = ev.model;
                    titleSub.textContent = ev.model;
                  }
                } else if (ev.type === 'error') {
                  throw new Error(ev.error || 'Model error');
                }
              }
            }
          }
        }
      } catch (e) {
        if (e && e.name === 'AbortError') {
          if (!aiMsg.text) aiMsg.text = '_Stopped._';
        } else {
          aiMsg.text = `**Error:** ${(e && e.message) || 'Could not reach the model right now.'}`;
        }
      } finally {
        if (paintRaf) { cancelAnimationFrame(paintRaf); paintRaf = 0; }
        aiMsg.streaming = false;
        streaming = false;
        abortCtrl = null;
        syncSendBtn();
        saveHistory();
        // Preserve scroll position at the top of the answer instead of snapping down to the bottom!
        renderMessages({ scrollMode: 'preserve' });
        requestAnimationFrame(() => inputTa.focus());
      }
    }

    function initOpen() {
      let sel = (initAnchor && initAnchor.selection) || '';
      if (!sel && window.getSelection) {
        const s = String(window.getSelection() || '').trim();
        if (s && s.length <= 1500 && !win.contains(window.getSelection().anchorNode)) sel = s;
      }
      anchor = initAnchor
        ? { ...initAnchor, selection: sel }
        : { scope: 'codebase', label: jobTitle || 'Codebase', selection: sel };
      scopeOverride = anchor.scope === 'codebase' ? 'codebase' : 'here';

      if (!isolatedThread) loadHistory();
      open = true;
      win.hidden = false;
      applyRect(defaultRect(triggerEl, cascadeIndex), false);
      paintContextBar();
      syncSendBtn();
      renderMessages({ scrollMode: 'latest-top' });
      requestAnimationFrame(() => inputTa.focus());
    }

    function close() {
      stopStream();
      open = false;
      removeEventListener('resize', onWinResize);
      win.remove();
      removeInstance(api);
    }

    const api = {
      id,
      close,
      isOpen: () => open,
      getRect: () => rect,
      setZ: (z) => { win.style.zIndex = String(z); },
      setFocused: (on) => { win.classList.toggle('is-front', !!on); },
      focus: () => { focusInstance(api); inputTa.focus(); },
    };

    initOpen();
    return api;
  }

  function openFor({ jobId, jobTitle, anchor, triggerEl, forceNew = false } = {}) {
    // Multi-window: if a window is already open, pressing the AI button again spawns ANOTHER
    // independent window (up to MAX_WINDOWS) so the user can read Window 1 while asking more doubts!
    if (instances.length >= MAX_WINDOWS) {
      toast(`Up to ${MAX_WINDOWS} Ask Doubt windows can be open at once — close one to open another.`);
      const top = instances[instances.length - 1];
      if (top) top.focus();
      return top;
    }
    const freshThread = forceNew || instances.length > 0;
    const inst = spawnWindow({
      jobId,
      jobTitle,
      anchor,
      triggerEl,
      freshThread,
      cascadeIndex: instances.length,
    });
    instances.push(inst);
    focusInstance(inst);
    return inst;
  }

  function close() {
    while (instances.length) instances[instances.length - 1].close();
  }

  function destroy() {
    close();
  }

  return {
    openFor,
    close,
    closeAll: close,
    destroy,
    isOpen: () => instances.length > 0,
    count: () => instances.length,
  };
}
