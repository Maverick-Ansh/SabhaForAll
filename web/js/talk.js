// Talk mode: sleek multi-agent & workflow chat with cute little-king agent badges,
// inline "+ Agent" creation, Nirmana MakeYourWorkFlow reflection, and instant dual-engine voice.
import { h, icon, setText, clear, autogrow } from './dom.js';
import { get, post, del, enc } from './api.js';
import { subscribe, getState, agents, agentById, defaultAgent, upsert, remove } from './store.js';
import { hueOf, greeting, fmtAgo, truncate, statusLabel, tone, planProgress } from './format.js';
import { md, renderInto } from './md.js';
import { toast } from './notify.js';
import { dispatchMission } from './composer.js';
import { nav } from './nav.js';
import { kingBadge, ROYAL_AVATARS } from './avatars.js';
import { voiceStatus, voiceReady, recordUtterance, transcribe, createSpeaker, openVoiceSettings, openVoiceMode } from './voice.js';

const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
const STEP_ICON = { search_memory: 'search', read_memory: 'file', web_search: 'search', read_page: 'eye' };
const HUES = ['lilac', 'sky', 'mint', 'sun', 'rose', 'coral'];

export function createTalk() {
  let agentId = null, threadId = null, mode = 'chat', railOpen = true, busyLocal = false;
  let multiMode = false;
  const selectedIds = new Set();           // active agents when multiMode is on
  let activeWf = null;                     // selected Nirmana workflow {id, name, nodes}
  let wfCatalog = { workflows: [], templates: [] };
  const rendered = new Set();              // message ids on screen
  const bubbles = new Map();               // message_id -> streaming bubble
  const cards = new Map();                 // mission_id -> Set(update fn)
  const narrow = () => matchMedia('(max-width: 760px)').matches;
  try { railOpen = !narrow() && localStorage.getItem('sabha.rail') !== '0'; } catch { /* ignore */ }

  // ---------- DOM ----------
  const railList = h('div.rail-list.scroll');
  const rail = h('aside.talk-rail', null,
    h('div.rail-head', null, h('span.micro', null, 'threads'),
      h('button.btn.ghost.sm.icon', { title: 'New thread', onclick: () => newThread() }, icon('plus', 15)),
      h('button.btn.ghost.sm.icon', { title: 'Hide threads', onclick: () => setRail(false) }, icon('chev-left', 15))),
    railList);
  const chips = h('div.talk-agents');
  const railBtn = h('button.btn.ghost.sm.icon.rail-open', { title: 'Show threads', onclick: () => setRail(true) }, icon('panel', 15));
  const col = h('div.talk-col');
  const scroller = h('div.talk-scroll.scroll', null, col);

  const ta = h('textarea.talk-input', { rows: 1, placeholder: 'Ask anything…', 'aria-label': 'Message' });
  const fit = autogrow(ta, 220);
  const modeBtns = ['chat', 'mission'].map((m) => h('button', { 'aria-pressed': String(m === mode), onclick: () => setMode(m) }, m === 'chat' ? 'Chat' : 'Mission'));
  let persistentOn = false;
  try { persistentOn = localStorage.getItem('sabha.talk.persistent') === '1'; } catch { /* ignore */ }
  const persistBtn = h('button', {
    type: 'button',
    class: 'tc-persist-btn' + (persistentOn ? ' on' : ''),
    'aria-pressed': String(persistentOn),
    title: 'Persistent Mode: model keeps going round after round, pushing deeper until you press Stop',
    onclick: () => {
      persistentOn = !persistentOn;
      persistBtn.classList.toggle('on', persistentOn);
      persistBtn.setAttribute('aria-pressed', String(persistentOn));
      composer.classList.toggle('persistent', persistentOn);
      try { localStorage.setItem('sabha.talk.persistent', persistentOn ? '1' : '0'); } catch { /* ignore */ }
      placeholder();
    },
  }, h('span.tc-inf', null, '∞'), 'Persistent');
  const planChk = h('input', { type: 'checkbox' });
  const planLbl = h('label.check.plan-first', { hidden: true }, planChk, 'plan first');
  const mic = h('button.btn.ghost.icon.mic', { title: 'Speak: click, talk, and it sends when you pause', onclick: toggleMic }, icon('mic', 17));
  let speakOn = false, speakId = null, speakNext = false, vmode = null;
  try { speakOn = localStorage.getItem('sabha.speak') === '1'; } catch { /* ignore */ }
  const speaker = createSpeaker({ onState: (s) => speakBtn.classList.toggle('speaking', s === 'speaking') });
  const speakBtn = h('button.btn.ghost.icon.speak', { title: 'Read replies aloud', 'aria-pressed': String(speakOn), onclick: () => {
    speakOn = !speakOn; speakBtn.setAttribute('aria-pressed', String(speakOn));
    try { localStorage.setItem('sabha.speak', speakOn ? '1' : '0'); } catch { /* ignore */ }
    if (!speakOn) speaker.stop();
  } }, icon('speaker', 17));
  const vmBtn = h('button.btn.ghost.icon.vmode', { title: 'Hands-free Voice Mode (works instantly)', onclick: startVoiceMode }, icon('wave', 17));
  const sendBtn = h('button.btn.ink.icon.send', { title: 'Send (Enter)', onclick: () => send() }, icon('up', 17));
  const stopBtn = h('button.btn.icon.stop', { title: 'Stop the reply', hidden: true, onclick: stopReply }, icon('stop', 15));
  const composer = h('div', { class: 'talk-composer card' + (persistentOn ? ' persistent' : '') }, ta,
    h('div.tc-row', null, h('div.seg.seg-sm', null, modeBtns), persistBtn, planLbl, h('span.spacer'), vmBtn, speakBtn, mic, stopBtn, sendBtn));

  // Nirmana workflow selector right inside Talk top bar
  const wfSelect = h('select.talk-wf-sel', {
    'aria-label': 'Run a Nirmana workflow in Talk',
    title: 'Pick any workflow you created in Nirmana to run it directly here',
    onchange: () => {
      const v = wfSelect.value;
      if (!v) { activeWf = null; }
      else {
        activeWf = (wfCatalog.workflows || []).find((w) => w.id === v)
          || (wfCatalog.favorites || []).find((w) => w.id === v)
          || (wfCatalog.templates || []).find((t) => t.id === v) || null;
      }
      renderChips();
      placeholder();
    },
  });

  const voiceBtn = h('button.btn.sm.ghost.talk-conv', { title: 'Voice settings (Instant Browser Voice + optional Box Neural Voice)', onclick: () => openVoiceSettings() },
    icon('gear', 14), h('span', null, 'Voice'));

  const main = h('main.talk-main', null,
    h('div.talk-top', null, railBtn, chips, wfSelect, voiceBtn),
    scroller,
    h('div.talk-foot', null, composer));
  const el = h('div', { class: 'view talk' + (railOpen ? '' : ' rail-closed'), 'data-view': 'talk' }, rail, main);

  ta.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
  });

  function setRail(open) { railOpen = open; el.classList.toggle('rail-closed', !open); if (!narrow()) { try { localStorage.setItem('sabha.rail', open ? '1' : '0'); } catch { /* ignore */ } } }
  function setMode(m) {
    mode = m;
    modeBtns.forEach((b, i) => b.setAttribute('aria-pressed', String(['chat', 'mission'][i] === m)));
    planLbl.hidden = m !== 'mission';
    composer.classList.toggle('mission', m === 'mission');
    placeholder();
  }
  function activeAgentsList() {
    const all = agents();
    if (multiMode && selectedIds.size) return all.filter((a) => selectedIds.has(a.id));
    const single = agentById(agentId);
    return single ? [single] : (all[0] ? [all[0]] : []);
  }
  function placeholder() {
    if (activeWf) {
      ta.placeholder = `Run Nirmana workflow “${activeWf.name}”…`;
      return;
    }
    const list = activeAgentsList();
    if (list.length > 1) {
      const names = list.map((a) => a.name).join(' + ');
      ta.placeholder = mode === 'mission' ? `Give a mission to ${names}…` : `Talk with ${names}…`;
      return;
    }
    const n = list[0] ? list[0].name : 'your agent';
    ta.placeholder = mode === 'mission' ? `Describe a mission for ${n}…` : `Ask ${n} anything…`;
  }

  // ---------- Nirmana workflows reflected in Talk ----------
  async function loadWorkflows() {
    try {
      wfCatalog = await get('/api/nirmana/workflows');
    } catch { return; }
    clear(wfSelect);
    wfSelect.append(h('option', { value: '' }, '⚡ Nirmana Plays'));
    const saved = wfCatalog.workflows || [];
    const favs = wfCatalog.favorites || [];
    const tpls = wfCatalog.templates || [];
    if (saved.length) {
      wfSelect.append(h('optgroup', { label: 'Your Nirmana Workflows' },
        saved.map((w) => h('option', { value: w.id, selected: activeWf && activeWf.id === w.id }, `✦ ${w.name}`))));
    }
    if (favs.length) {
      wfSelect.append(h('optgroup', { label: '★ Fan Favourites' },
        favs.map((f) => h('option', { value: f.id, selected: activeWf && activeWf.id === f.id }, `★ ${f.name}`))));
    }
    if (tpls.length) {
      wfSelect.append(h('optgroup', { label: 'Starter Plays' },
        tpls.map((t) => h('option', { value: t.id, selected: activeWf && activeWf.id === t.id }, t.name))));
    }
    if (activeWf && !saved.some((w) => w.id === activeWf.id) && !favs.some((f) => f.id === activeWf.id) && !tpls.some((t) => t.id === activeWf.id)) {
      activeWf = null;
      wfSelect.value = '';
    }
    wfSelect.classList.toggle('on', !!activeWf);
  }

  // ---------- cute royal agent chips + Multi toggle + "+ Agent" creator ----------
  function renderChips() {
    clear(chips);
    const list = agents();
    for (const a of list) {
      const isOn = !activeWf && (multiMode ? selectedIds.has(a.id) : a.id === agentId);
      chips.appendChild(h('button', {
        class: 'agent-chip royal-chip' + (isOn ? ' on' : ''),
        'data-hue': hueOf(a),
        title: a.role ? `${a.name} · ${a.role}` : a.name,
        onclick: () => {
          activeWf = null;
          wfSelect.value = '';
          wfSelect.classList.remove('on');
          if (multiMode) {
            if (selectedIds.has(a.id) && selectedIds.size > 1) selectedIds.delete(a.id);
            else selectedIds.add(a.id);
            agentId = [...selectedIds][0] || a.id;
            renderChips();
            placeholder();
          } else {
            selectAgent(a.id);
          }
        },
      }, kingBadge(a, 15), h('span', null, a.name)));
    }
    // Cute Multi-agent toggle pill
    if (list.length > 1) {
      chips.appendChild(h('button', {
        class: 'agent-chip sm multi-chip' + (multiMode && !activeWf ? ' on' : ''),
        title: 'Toggle Multi-Agent mode: pick multiple agents to talk & run missions together',
        onclick: () => {
          activeWf = null;
          wfSelect.value = '';
          wfSelect.classList.remove('on');
          multiMode = !multiMode;
          if (multiMode) {
            selectedIds.clear();
            if (agentId) selectedIds.add(agentId);
            const other = list.find((x) => x.id !== agentId);
            if (other) selectedIds.add(other.id);
          }
          renderChips();
          placeholder();
        },
      }, kingBadge('tiara', 13), h('span', null, multiMode ? `Multi (${selectedIds.size})` : 'Multi')));
    }
    // Cute "+ Agent" creator pill right in Talk top bar
    chips.appendChild(h('button', {
      class: 'agent-chip sm add-agent-chip',
      title: 'Make your own custom agent right here',
      onclick: () => openCreateAgent(),
    }, icon('plus', 13), h('span', null, 'Agent')));
  }

  function openCreateAgent() {
    let pickAvatar = 'crown';
    let pickHue = HUES[agents().length % HUES.length];
    const models = Object.values(getState().models || {});
    const nameIn = h('input.input', { placeholder: 'e.g. Arya, Kavi, Quant King, Debugger…' });
    const roleIn = h('input.input', { placeholder: 'e.g. systems architect, sharp critic, fast coder' });
    const personaIn = h('textarea.input', { rows: 3, placeholder: 'How should this agent think and talk? (optional)' });
    const modelSel = h('select.input', null,
      models.length
        ? models.map((m) => h('option', { value: m.id }, `${m.name}${m.status === 'ready' ? '' : ' (' + m.status + ')'}`))
        : [h('option', { value: '' }, 'Default loaded model')]);

    const avatarGrid = h('div.ag-av-grid');
    const hueRow = h('div.ag-hue-row');
    const paintPickers = () => {
      clear(avatarGrid);
      for (const av of ROYAL_AVATARS) {
        avatarGrid.append(h('button.ag-av-btn' + (pickAvatar === av.id ? '.on' : ''), {
          type: 'button', 'data-hue': pickHue, title: av.label,
          onclick: () => { pickAvatar = av.id; paintPickers(); },
        }, kingBadge(av.id, 20), h('span', null, av.label)));
      }
      clear(hueRow);
      for (const hu of HUES) {
        hueRow.append(h('button.ag-hue-btn' + (pickHue === hu ? '.on' : ''), {
          type: 'button', 'data-hue': hu, title: hu,
          onclick: () => { pickHue = hu; paintPickers(); },
        }, kingBadge(pickAvatar, 14)));
      }
    };
    paintPickers();

    const close = () => { overlay.remove(); modal.remove(); removeEventListener('keydown', onKey, true); };
    const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
    const saveBtn = h('button.btn.brand', {
      onclick: async () => {
        const name = nameIn.value.trim();
        if (!name) { nameIn.focus(); return; }
        saveBtn.disabled = true;
        try {
          const ag = await post('/api/agents', {
            name,
            role: roleIn.value.trim(),
            persona: personaIn.value.trim(),
            model_id: modelSel.value || (models[0] ? models[0].id : ''),
            hue: pickHue,
            avatar: pickAvatar,
          });
          upsert('agents', ag);
          if (multiMode) selectedIds.add(ag.id);
          else selectAgent(ag.id);
          renderChips();
          placeholder();
          toast(`${ag.name} joined your Sabha!`, { tone: 'mint' });
          close();
        } catch (e) {
          toast('Could not create agent', { sub: e.message, tone: 'coral' });
          saveBtn.disabled = false;
        }
      },
    }, kingBadge('crown', 14), 'Create Agent');

    const overlay = h('div.overlay', { onclick: close });
    const modal = h('div.modal.ag-create-modal', { role: 'dialog', 'aria-label': 'Make your own agent' },
      h('div.modal-head', null,
        h('div.modal-title', null, 'Make your own agent'),
        h('button.btn.ghost.icon', { 'aria-label': 'Close', onclick: close }, icon('x', 16))),
      h('div.ag-create-body', null,
        h('div.ag-field', null, h('span.micro', null, 'Pick a cute royal crest'), avatarGrid),
        h('div.ag-field', null, h('span.micro', null, 'Accent color'), hueRow),
        h('div.ag-row-2', null,
          h('label.ag-field', null, h('span.micro', null, 'Name'), nameIn),
          h('label.ag-field', null, h('span.micro', null, 'Role'), roleIn)),
        h('label.ag-field', null, h('span.micro', null, 'Model on your box'), modelSel),
        h('label.ag-field', null, h('span.micro', null, 'Personality / Instructions'), personaIn),
        h('div.ag-create-foot', null, h('button.btn.ghost', { onclick: close }, 'Cancel'), saveBtn)));
    addEventListener('keydown', onKey, true);
    document.body.append(overlay, modal);
    requestAnimationFrame(() => nameIn.focus());
  }

  // ---------- threads (persistently saved in <data>/state.json) ----------
  function threadsSorted() { return Object.values(getState().threads).sort((a, b) => (b.updated_ts || 0) - (a.updated_ts || 0)); }
  function renderRail() {
    clear(railList);
    const list = threadsSorted();
    if (!list.length) railList.appendChild(h('div.empty-note', null, 'No threads yet.'));
    for (const t of list) {
      const a = agentById(t.agent_id);
      let armed = false;
      const delBtn = h('button.rail-del', { title: 'Delete thread', onclick: async (e) => {
        e.stopPropagation();
        if (!armed) { armed = true; delBtn.classList.add('armed'); setText(delBtn, 'delete?'); setTimeout(() => { armed = false; delBtn.classList.remove('armed'); clear(delBtn).appendChild(icon('x', 12)); }, 2500); return; }
        try { await del(`/api/threads/${enc(t.id)}`); remove('threads', t.id); if (t.id === threadId) openThread(null); } catch (err) { toast('Could not delete', { sub: err.message, tone: 'coral' }); }
      } }, icon('x', 12));
      railList.appendChild(h('div', { class: 'rail-item' + (t.id === threadId ? ' on' : ''), 'data-hue': hueOf(a), role: 'button', tabindex: 0, onclick: () => { selectAgent(t.agent_id, false); openThread(t.id); if (narrow()) setRail(false); } },
        kingBadge(a, 14), h('div.rail-text', null, h('div.rail-title.ellipsis', null, t.title || 'New thread'), h('div.rail-sub.micro', null, `${a ? a.name : 'Council'} · ${fmtAgo(t.updated_ts)}`)), t.busy ? h('span.rail-busy') : null, delBtn));
    }
  }
  function selectAgent(id, pickThread = true) {
    agentId = id;
    if (!multiMode) { selectedIds.clear(); if (id) selectedIds.add(id); }
    renderChips(); placeholder();
    if (pickThread) {
      const t = threadsSorted().find((x) => x.agent_id === id);
      openThread(t ? t.id : null);
    }
  }
  function newThread() { openThread(null); ta.focus(); }

  async function openThread(id) {
    threadId = id;
    rendered.clear(); bubbles.clear(); cards.clear();
    clear(col);
    renderRail(); updateBusy();
    if (!id) { renderGreeting(); return; }
    col.appendChild(h('div.talk-loading.micro', null, 'opening thread…'));
    try {
      const t = await get(`/api/threads/${enc(id)}`);
      if (threadId !== id) return;
      clear(col);
      for (const m of t.messages || []) addMessage(m, false);
      if (!(t.messages || []).length) renderGreeting();
      toBottom(true);
    } catch (e) {
      clear(col); col.appendChild(h('div.empty-note', null, `Could not open this thread: ${e.message}`));
    }
  }

  // Sleek, minimal greeting — NO verbose blurb, NO prediction chips
  function renderGreeting() {
    const [a, b] = greeting();
    col.appendChild(h('div.greeting.greeting-sleek', null,
      h('h1.display', null, a, h('br'), h('span.greet-2', null, b))));
  }

  // ---------- messages ----------
  function addMessage(m, live) {
    if (!m || rendered.has(m.id)) return;
    rendered.add(m.id);
    col.querySelector('.greeting')?.remove();
    if (m.mission_id) { col.appendChild(missionCard(m, live)); return; }
    if (m.role === 'user') { col.appendChild(h('div.msg.user', { 'data-id': m.id }, h('div.bubble', null, m.content || ''))); return; }
    if (m.role === 'system') { col.appendChild(h('div.msg.system', null, h('span.micro', null, m.content || ''))); return; }
    const b = assistantBubble(m.id, {
      agent_id: m.agent_id,
      name: m.agent_name,
      role: m.agent_role,
      hue: m.agent_hue,
      avatar: m.agent_avatar,
      meta: m.meta,
    });
    b.thinking = m.thinking || ''; b.text = m.content || '';
    for (const st of m.steps || []) addStep(b, st);
    paintBubble(b, true);
  }
  function assistantBubble(id, info = {}) {
    let b = bubbles.get(id);
    if (b) return b;
    const a = agentById(info.agent_id || agentId);
    const whoName = info.name || (a ? a.name : 'Agent');
    const whoHue = info.hue || hueOf(a);
    const badgeArg = info.avatar || a || { name: whoName, role: info.role || '' };
    const meta = info.meta || {};
    const thinkBody = h('div.thought-body');
    const thinkHead = h('button.thought-head', { onclick: () => { b.userToggled = true; b.think.classList.toggle('open'); } }, h('span.micro', null, 'thought'), h('span.thought-live'), icon('chev-down', 13));
    const think = h('div.thought', { hidden: true }, thinkHead, thinkBody);
    const content = h('div.md.answer');
    const stepsEl = h('div.steps', { hidden: true });
    const whoRow = h('div.msg-who', null,
      kingBadge(badgeArg, 15),
      h('span.micro', null, whoName),
      info.role ? h('span.msg-tag', null, info.role) : null,
      meta.workflow ? h('span.msg-tag.wf', null, `${meta.workflow}${meta.round ? ` · R${meta.round}` : ''}`) : null,
      meta.approved === true ? h('span.msg-tag.ok', null, '✓ APPROVED') : null);
    const elx = h('div.msg.agent', { 'data-hue': whoHue, 'data-id': id }, whoRow, think, stepsEl, content);
    col.appendChild(elx);
    b = { id, el: elx, think, thinkBody, content, stepsEl, nSteps: 0, text: '', thinking: '', timer: 0, userToggled: false };
    bubbles.set(id, b);
    rendered.add(id);
    return b;
  }
  function addStep(b, st) {
    if (!st) return;
    b.stepsEl.hidden = false; b.nSteps += 1;
    b.stepsEl.appendChild(h('div.step', { title: st.id || st.url || '' }, icon(STEP_ICON[st.tool] || 'search', 13),
      h('span', null, st.label || st.tool), st.result ? h('span.dim', null, ` · ${st.result}`) : null));
  }
  function paintBubble(b, final) {
    if (b.thinking) { b.think.hidden = false; b.thinkBody.textContent = b.thinking; }
    if (!b.userToggled) b.think.classList.toggle('open', !b.text && !final);
    b.el.classList.toggle('streaming', !final);
    b.el.classList.toggle('waiting', !final && !b.text && !b.thinking);
    if (final) { clearTimeout(b.timer); b.timer = 0; renderInto(b.content, b.text); return; }
    if (!b.timer) b.timer = setTimeout(() => { b.timer = 0; renderInto(b.content, b.text); toBottom(); }, 140);
  }

  function missionCard(msg, live) {
    const mid = msg.mission_id;
    const isReport = Array.from(col.querySelectorAll('.mcard')).some((c) => c.dataset.mission === mid);
    const statusEl = h('span.status');
    const title = h('div.mcard-title.display');
    const bar = h('div.mcard-bar', null, h('span'));
    const progLbl = h('span.micro');
    const nowEl = h('div.mcard-now.ellipsis');
    const body = h('div.mcard-body');
    const agentChip = h('span.chip.hue');
    const card = h('div', { class: 'mcard' + (isReport ? ' report' : ''), 'data-mission': mid },
      h('div.mcard-head', null, h('span.micro', null, isReport ? 'report' : 'mission'), statusEl, agentChip),
      title,
      isReport ? null : h('div.mcard-prog', null, bar, progLbl),
      isReport ? null : nowEl,
      body,
      h('div.mcard-actions', null,
        h('button.btn.sm', { onclick: () => nav.watchMission(mid) }, icon('orbit', 14), 'Watch'),
        h('button.btn.sm', { onclick: () => nav.openMission(mid, isReport ? 'report' : 'plan') }, icon('layers', 14), 'Open')));
    const update = () => {
      const m = getState().missions[mid];
      const a = agentById(m ? m.agent_id : agentId);
      card.dataset.hue = hueOf(a);
      clear(agentChip).append(kingBadge(a, 13), a ? a.name : 'agent');
      statusEl.className = 'status ' + tone(m ? m.status : 'queued');
      setText(statusEl, m ? statusLabel(m.status) : 'gone');
      setText(title, truncate((m && m.title) || msg.content || 'Mission', 120));
      if (!isReport) {
        const p = planProgress(m && m.plan);
        bar.firstChild.style.width = Math.round(p.frac * 100) + '%';
        setText(progLbl, p.total ? `${p.done} / ${p.total} steps` : m && m.stats ? `${m.stats.steps || 0} steps · ${m.stats.tool_calls || 0} tools` : '');
        const act = getState().act.missions[mid];
        setText(nowEl, m && tone(m.status) === 'running' && act ? act.now : m && m.status === 'awaiting_approval' ? 'waiting for your approval' : '');
        nowEl.hidden = !nowEl.textContent;
      }
      const hasLater = !isReport && Array.from(col.querySelectorAll('.mcard.report')).some((c) => c.dataset.mission === mid);
      const text = isReport ? (msg.content || (m && m.result_text) || '') : (!hasLater && m && m.status === 'done' ? m.result_text : '');
      const err = m && m.status === 'failed' && m.error && !hasLater ? m.error : '';
      if (body._t !== text + '|' + err) {
        body._t = text + '|' + err;
        clear(body);
        if (text) body.appendChild(md(text, 'mcard-md'));
        if (err) body.appendChild(h('div.mcard-err', null, err));
      }
    };
    if (!cards.has(mid)) cards.set(mid, new Set());
    cards.get(mid).add(update);
    update();
    const m = getState().missions[mid];
    if (live && (isReport || (m && m.status === 'done'))) celebrate(card);
    if (isReport) setTimeout(() => cards.get(mid) && cards.get(mid).forEach((f) => f()), 0);
    return card;
  }
  function celebrate(card) {
    card.classList.add('celebrate');
    card.appendChild(h('span.sunburst', { 'aria-hidden': 'true' }));
    setTimeout(() => card.classList.remove('celebrate'), 2400);
  }

  // ---------- sending (single agent, multi-agent, OR Nirmana workflow!) ----------
  async function ensureThread() {
    if (threadId) return threadId;
    const primary = activeAgentsList()[0];
    const aid = primary ? primary.id : agentId;
    const t = await post('/api/threads', { agent_id: aid });
    upsert('threads', t);
    threadId = t.id;
    renderRail();
    return t.id;
  }
  async function postChat(text, voice) {
    const tid = await ensureThread();
    busyLocal = true; updateBusy();
    const payload = { content: text, voice: !!voice, persistent: persistentOn };
    if (activeWf) {
      payload.workflow_id = activeWf.id;
    } else if (multiMode && selectedIds.size > 1) {
      payload.agent_ids = [...selectedIds];
    } else if (agentId) {
      payload.agent_ids = [agentId];
    }
    const r = await post(`/api/threads/${enc(tid)}/messages`, payload);
    if (r && r.user) addMessage(r.user, true);
    if (r && r.assistant_id && !bubbles.has(r.assistant_id)) paintBubble(assistantBubble(r.assistant_id), false);
    toBottom(true);
    return r && r.assistant_id;
  }
  async function send(opts = {}) {
    const text = ta.value.trim();
    if (!text) return;
    const list = activeAgentsList();
    if (!list.length && !activeWf) { toast('Create an agent first', { sub: 'Click + Agent above to make one.', tone: 'sun' }); return; }
    ta.value = ''; fit();
    try {
      const tid = await ensureThread();
      if (mode === 'mission' && !activeWf) {
        // Dispatch to all selected agents so multi-agent missions work seamlessly!
        for (const a of list) {
          await dispatchMission({ prompt: text, agent_id: a.id, require_plan_approval: planChk.checked, thread_id: tid });
        }
      } else {
        speaker.stop();
        const st = opts.voice ? await voiceStatus() : null;
        const speak = speakOn || !!(opts.voice && (!st || !st.settings || st.settings.auto_speak !== false));
        speakId = null; speakNext = speak;
        const id = await postChat(text, opts.voice);
        if (speak && id) speakId = id;
        speakNext = false;
      }
      toBottom(true);
    } catch (e) {
      busyLocal = false; updateBusy();
      ta.value = text; fit();
      toast('Not sent', { sub: e.message, tone: 'coral' });
    }
  }
  async function stopReply() {
    if (!threadId) return;
    try { await post(`/api/threads/${enc(threadId)}/stop`); } catch (e) { toast('Could not stop', { sub: e.message, tone: 'coral' }); }
  }
  function updateBusy() {
    const t = threadId && getState().threads[threadId];
    const busy = busyLocal || !!(t && t.busy);
    stopBtn.hidden = !busy; sendBtn.hidden = busy;
  }

  // ---------- voice (Box Whisper/Kokoro OR Instant Browser Web Speech!) ----------
  let rec = null, boxRec = null;
  async function toggleMic() {
    if (boxRec) { boxRec.stop(); return; }
    if (rec) { rec.stop(); return; }
    const st = await voiceStatus();
    if (voiceReady(st)) {
      try {
        mic.classList.add('listening');
        boxRec = await recordUtterance({ onLevel: (v) => mic.style.setProperty('--lvl', v.toFixed(3)) });
        const blob = await boxRec.done;
        boxRec = null;
        mic.classList.remove('listening');
        if (!blob) { toast('Did not hear anything', { tone: 'sun' }); return; }
        mic.classList.add('busy');
        const r = await transcribe(blob);
        mic.classList.remove('busy');
        const text = (r.text || '').trim();
        if (!text) { toast('Did not catch that', { tone: 'sun' }); return; }
        ta.value = (ta.value ? ta.value.replace(/\s*$/, ' ') : '') + text; fit();
        send({ voice: true });
      } catch (e) {
        boxRec = null; mic.classList.remove('listening', 'busy');
        toast('Microphone', { tone: 'coral', sub: e.message });
      }
      return;
    }
    if (!Speech) { toast('Microphone speech recognition not supported here', { tone: 'sun', sub: 'Open Voice (top right) to install Box Whisper.' }); return; }
    rec = new Speech();
    rec.lang = navigator.language || 'en-US';
    rec.interimResults = true;
    const base = ta.value ? ta.value.replace(/\s*$/, ' ') : '';
    let heardText = '';
    rec.onresult = (e) => {
      let s = '';
      for (const r of e.results) s += r[0].transcript;
      heardText = s.trim();
      ta.value = (base ? base + ' ' : '') + heardText;
      fit();
    };
    rec.onend = () => {
      rec = null;
      mic.classList.remove('listening');
      if (heardText) send({ voice: true });
      else ta.focus();
    };
    rec.onerror = () => { rec = null; mic.classList.remove('listening'); };
    mic.classList.add('listening');
    rec.start();
  }

  async function startVoiceMode() {
    if (!activeAgentsList().length && !activeWf) { toast('Create an agent first', { tone: 'sun' }); return; }
    const st = await voiceStatus(true);
    const ready = voiceReady(st);
    if (!ready && !Speech) { openVoiceSettings(); return; }
    speaker.stop();
    const list = activeAgentsList();
    const name = activeWf ? activeWf.name : list.map((a) => a.name).join(' + ');
    vmode = openVoiceMode({
      agentName: name || 'Sabha',
      boxReady: ready,
      send: (text) => postChat(text, true),
      onClose: () => { vmode = null; },
    });
  }

  function atBottom() { return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80; }
  function toBottom(force) { if (force || atBottom()) requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; }); }

  // ---------- live events ----------
  subscribe('delta', (ev) => {
    if (ev.thread_id !== threadId) return;
    const d = ev.data || {};
    const stick = atBottom();
    const b = assistantBubble(d.message_id, {
      agent_id: d.agent_id || ev.agent_id,
      name: d.agent_name,
      hue: d.agent_hue,
      avatar: d.agent_avatar,
    });
    if (d.thinking) b.thinking += d.thinking;
    if (d.text) {
      b.text += d.text;
      if (speakNext && !speakId) speakId = d.message_id;
      if (vmode) vmode.onDelta(d.message_id, d.text);
      else if (d.message_id === speakId) speaker.feed(d.text);
    }
    if (d.step) addStep(b, d.step);
    paintBubble(b, false);
    if (stick) toBottom(true);
  });
  subscribe('chatdone', (ev) => {
    const mid = (ev.data || {}).message_id;
    if (vmode) vmode.onDone(mid);
    else if (mid && mid === speakId) { speaker.flush(); speakId = null; }
    const b = bubbles.get(mid);
    if (b) paintBubble(b, true);
  });
  subscribe('message', (ev) => {
    const m = (ev.data || {}).message;
    if (!m || ev.thread_id !== threadId) return;
    const b = bubbles.get(m.id);
    if (b) { b.text = m.content || b.text; b.thinking = m.thinking || b.thinking; if (!b.nSteps) for (const st of m.steps || []) addStep(b, st); paintBubble(b, true); return; }
    const stick = atBottom();
    addMessage(m, true);
    if (m.role === 'assistant' && speakOn && !vmode && m.content) speaker.say(m.content);
    if (stick) toBottom(true);
  });
  const refreshCards = (id) => { const s = cards.get(id); if (s) s.forEach((f) => f()); };
  subscribe('missions', ({ mission, id }) => refreshCards(mission ? mission.id : id));
  subscribe('activity', (ev) => { if (ev && ev.mission_id) refreshCards(ev.mission_id); });
  subscribe('threads', () => {
    const t = threadId && getState().threads[threadId];
    if (t && !t.busy) busyLocal = false;
    renderRail(); updateBusy();
  });
  subscribe('agents', () => { renderChips(); placeholder(); });
  subscribe('reset', () => {
    if (!agentId || !agentById(agentId)) { const a = defaultAgent(); agentId = a ? a.id : null; }
    if (agentId && !selectedIds.size) selectedIds.add(agentId);
    renderChips(); placeholder(); renderRail(); loadWorkflows();
    if (!col.firstChild) { const t = threadsSorted().find((x) => x.agent_id === agentId); openThread(t ? t.id : null); }
  });

  return {
    el,
    openThreadById(id) {
      const t = getState().threads && getState().threads[id];
      if (t && t.agent_id) selectAgent(t.agent_id, false);
      openThread(id);
    },
    setActive(on) {
      if (on) {
        loadWorkflows();
        requestAnimationFrame(() => ta.focus({ preventScroll: true }));
        updateBusy();
      }
    },
  };
}
