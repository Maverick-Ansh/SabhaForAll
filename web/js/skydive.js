// Skydive (docs/SKYDIVE.md section 7): computer-use agent whose brain runs on this box (Holo4 via llama.cpp)
// and whose hands drive an agent-owned Chrome on the user's laptop.
// Untrusted text (model thoughts, page titles/URLs, tool arguments, approval fields) ONLY ever goes through
// dom.js h() / textContent — never innerHTML. Approvals are strictly read-only here (laptop-only consent).
import { h, icon, clear, replace, setText } from './dom.js';
import { get, post, enc, getToken } from './api.js';
import { fmtAgo, truncate } from './format.js';
import { toast } from './notify.js';

const STATE_LABEL = {
  queued: ['queued', 'queued'],
  running: ['running', 'running'],
  waiting_user: ['needs', 'waiting for you'],
  done: ['done', 'done'],
  failed: ['failed', 'failed'],
  stopped: ['done', 'stopped'],
};

const RESULT_TONE = {
  done: 'ok',
  blocked: 'warn',
  denied: 'bad',
  failed: 'bad',
  stopped: 'muted',
};

const ACTIVE_STATES = new Set(['queued', 'running', 'waiting_user']);

function parseArgs(raw) {
  if (raw && typeof raw === 'object') return raw;
  if (typeof raw !== 'string' || !raw.trim()) return {};
  try {
    const v = JSON.parse(raw);
    return v && typeof v === 'object' ? v : {};
  } catch {
    return {};
  }
}

// Format a model tool call as a short readable sentence (e.g. click "Run all").
export function formatToolCall(call) {
  if (!call || typeof call !== 'object') return 'step';
  const name = String(call.name || call.kind || 'action');
  const a = parseArgs(call.arguments != null ? call.arguments : call);
  const target = a.element
    ? `"${truncate(a.element, 64)}"`
    : (a.id != null ? `element #${a.id}` : (a.x != null && a.y != null ? `(${a.x}, ${a.y})` : ''));

  switch (name) {
    case 'click': {
      const verb = a.clicks === 2 ? 'double-click' : (a.button === 'right' ? 'right-click' : (a.button === 'middle' ? 'middle-click' : 'click'));
      return target ? `${verb} ${target}` : verb;
    }
    case 'type': {
      const txt = a.text != null ? `"${truncate(String(a.text), 64)}"` : '';
      const into = target ? ` into ${target}` : '';
      const extra = [a.clear ? 'clearing first' : '', a.submit ? 'and press Enter' : ''].filter(Boolean).join(', ');
      return `type ${txt}${into}${extra ? ' (' + extra + ')' : ''}`.trim();
    }
    case 'press':
      return `press ${a.keys || 'key'}`;
    case 'scroll': {
      const dir = a.direction || 'down';
      const amt = a.amount != null ? ` (${a.amount} screens)` : '';
      return `scroll ${dir}${amt}`;
    }
    case 'hover':
      return target ? `hover ${target}` : 'hover';
    case 'drag':
      return `drag (${a.from_x ?? '?'}, ${a.from_y ?? '?'}) to (${a.to_x ?? '?'}, ${a.to_y ?? '?'})`;
    case 'select_option':
    case 'select': {
      const opt = a.option != null ? `"${truncate(String(a.option), 60)}"` : 'option';
      return target ? `select ${opt} in ${target}` : `select ${opt}`;
    }
    case 'navigate':
      return `open ${truncate(String(a.url || ''), 100)}`;
    case 'back':
      return 'go back';
    case 'forward':
      return 'go forward';
    case 'reload':
      return 'reload page';
    case 'new_tab':
      return `open new tab ${truncate(String(a.url || ''), 90)}`.trim();
    case 'switch_tab':
      return `switch to tab ${a.tab || ''}`.trim();
    case 'close_tab':
      return `close tab ${a.tab || ''}`.trim();
    case 'dialog':
      return `${a.accept ? 'accept' : 'dismiss'} dialog${a.text ? ` ("${truncate(String(a.text), 60)}")` : ''}`;
    case 'wait':
      return `wait ${a.seconds ?? ''}s${a.until_text ? ` for "${truncate(String(a.until_text), 50)}"` : ''}`;
    case 'ask_user':
      return `ask you: "${truncate(String(a.question || ''), 90)}"`;
    case 'answer':
      return 'finish and answer';
    default: {
      const keys = Object.keys(a).filter((k) => k !== 'kind').slice(0, 3);
      const summary = keys.map((k) => `${k}=${truncate(String(a[k]), 32)}`).join(', ');
      return summary ? `${name} (${summary})` : name;
    }
  }
}

function isApprovalResolved(ap) {
  if (!ap || typeof ap !== 'object') return true;
  if (ap.resolved) return true;
  if (ap.decision) return true;
  const st = String(ap.status || '').toLowerCase();
  if (st && st !== 'pending' && st !== 'waiting') return true;
  if (ap.expires && Number(ap.expires) < Date.now() / 1000) return true;
  return false;
}

export function createSkydive() {
  let active = false;
  let connected = false;
  let runningId = null;
  let modelInfo = null;
  let selectedId = null;
  let tasks = [];                 // newest first
  const stepsByTask = new Map();  // taskId -> Array<step>
  const logLoaded = new Set();    // tasks whose saved step log was fetched (after a reload the feed starts empty)
  const approvals = new Map();    // approvalId -> approval object (pending only)
  const latestShotByTask = new Map(); // taskId -> { shot_id, url, title, n }
  let pinnedShot = null;          // { taskId, shot_id, url, title, n } when user clicks an older step
  let currentBlobUrl = null;
  let loadedShotId = null;
  let shotReqSeq = 0;
  let tickTimer = 0;
  let loadedOnce = false;
  let linkGen = 0;
  let taskGen = 0;

  const el = h('section.view.skydive');
  const scroll = h('div.sk-scroll');
  el.append(scroll);

  // ---------- Header: title, laptop connection state, model chip, BIG STOP button
  const linkDot = h('span.sk-link-dot');
  const linkLabel = h('span.sk-link-label', null, 'Laptop not connected');
  const linkHint = h('code.sk-link-hint', null, 'run: python -m sabha.skydive.hands run');
  const linkPill = h('div.sk-link-pill.off', { role: 'status' }, linkDot, linkLabel);
  const modelChip = h('span.chip.mono.sk-model-chip', { hidden: true });
  const stopAllBtn = h('button.btn.sk-stop-all', {
    type: 'button',
    title: 'Stop all Skydive tasks and latch STOP on the laptop',
    onclick: () => stopAll(),
  }, icon('stop', 16), h('span', null, 'STOP'));

  const head = h('header.sk-head', null,
    h('div.sk-head-left', null,
      h('div.sk-title-row', null,
        h('h1', null, 'Skydive'),
        modelChip),
      h('div.sk-conn-row', null, linkPill, linkHint)),
    h('div.sk-head-right', null, stopAllBtn));

  // ---------- Task composer (Enter = submit)
  const taskInput = h('textarea.textarea.sk-task-in', {
    rows: 2,
    placeholder: 'Tell Skydive what to do in its Chrome browser… (Enter to run, Shift+Enter for newline)',
    'aria-label': 'New Skydive task',
    onkeydown: (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submitTask();
      }
    },
  });
  const submitBtn = h('button.btn.brand.sk-submit', { type: 'button', onclick: () => submitTask() },
    icon('send', 14), h('span', null, 'Run task'));
  const composerCard = h('div.card.sk-composer', null,
    taskInput,
    h('div.sk-composer-foot', null,
      h('span.sk-hint', null, 'Runs inside the agent-owned Chrome on your laptop. Risky clicks wait for your approval there.'),
      submitBtn));

  // ---------- Pending approvals (read-only)
  const approvalsWrap = h('div.sk-approvals', { hidden: true });

  // ---------- Left rail: task list
  const taskCount = h('span.sk-sec-n');
  const taskListEl = h('div.sk-tasks');
  const leftCol = h('div.sk-left', null,
    approvalsWrap,
    h('div.card.sk-tasks-card', null,
      h('div.sk-sec-h', null, h('h2', null, 'Tasks'), taskCount),
      taskListEl));

  // ---------- Right pane: selected task detail, question/answer, follow-up, screenshot, live steps
  const rightCol = h('div.sk-right');

  // Persistent interactive pieces inside rightCol (reused cleanly so typing never loses focus on live events!)
  const detailEmpty = h('div.card.sk-empty-card', null,
    h('div.sk-empty-ic', null, icon('compass', 24)),
    h('h3', null, 'No task selected'),
    h('p', null, 'Type a task above and press Enter. Steps, screenshots, and questions appear here live.'));

  const detailWrap = h('div.sk-detail', { hidden: true });

  // Task header card
  const dtState = h('span.status');
  const dtMeta = h('span.sk-dt-meta');
  const dtStopBtn = h('button.btn.danger.sm', { type: 'button', onclick: () => stopSelected() }, icon('stop', 13), 'Stop task');
  const dtTitle = h('h2.sk-dt-title');
  const dtResultBox = h('div.sk-outcome', { hidden: true });
  const dtHeadCard = h('div.card.sk-dt-head', null,
    h('div.sk-dt-top', null, dtState, dtMeta, h('span.spacer'), dtStopBtn),
    dtTitle,
    dtResultBox);

  // Waiting-for-user question + answer card
  const askText = h('div.sk-ask-q');
  const askInput = h('input.input.sk-ask-in', {
    type: 'text',
    placeholder: 'Type your answer and press Enter…',
    'aria-label': 'Answer to Skydive question',
    onkeydown: (e) => {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        sendMessage(askInput, askBtn);
      }
    },
  });
  const askBtn = h('button.btn.brand.sm', { type: 'button', onclick: () => sendMessage(askInput, askBtn) }, icon('send', 13), 'Answer');
  const askCard = h('div.card.sk-ask-card', { hidden: true },
    h('div.sk-ask-h', null, icon('chat', 15), h('span', null, 'Skydive is asking you')),
    askText,
    h('div.sk-ask-form', null, askInput, askBtn));

  // Follow-up / correction bar while task runs
  const followInput = h('input.input.sk-follow-in', {
    type: 'text',
    placeholder: 'Send a follow-up or correction while this task runs… (Enter)',
    'aria-label': 'Follow-up message',
    onkeydown: (e) => {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        sendMessage(followInput, followBtn);
      }
    },
  });
  const followBtn = h('button.btn.sm', { type: 'button', onclick: () => sendMessage(followInput, followBtn) }, icon('send', 13), 'Send');
  const followCard = h('div.card.sk-follow-card', { hidden: true },
    h('span.micro', null, 'Steer live'),
    h('div.sk-follow-row', null, followInput, followBtn));

  // Screenshot card
  const shotBadge = h('span.sk-sec-n');
  const shotResetBtn = h('button.btn.ghost.sm', {
    type: 'button',
    hidden: true,
    onclick: () => { pinnedShot = null; refreshShot(); paintSteps(); },
  }, 'Back to latest');
  const shotPageTitle = h('div.sk-shot-title');
  const shotPageUrl = h('div.sk-shot-url.mono');
  const shotImg = h('img.sk-shot-img', { alt: 'Latest browser screenshot', hidden: true });
  const shotEmpty = h('div.sk-shot-empty', null, 'Waiting for the first screenshot…');
  const shotCard = h('div.card.sk-shot-card', null,
    h('div.sk-sec-h', null, h('h2', null, 'Screen'), shotBadge, h('span.spacer'), shotResetBtn),
    h('div.sk-shot-bar', null, shotPageTitle, shotPageUrl),
    h('div.sk-shot-frame', null, shotImg, shotEmpty));

  // Steps feed card
  const stepsCount = h('span.sk-sec-n');
  const stepsFeed = h('div.sk-steps');
  const stepsCard = h('div.card.sk-steps-card', null,
    h('div.sk-sec-h', null, h('h2', null, 'Steps'), stepsCount),
    stepsFeed);

  detailWrap.append(dtHeadCard, askCard, followCard, shotCard, stepsCard);
  rightCol.append(detailEmpty, detailWrap);

  const grid = h('div.sk-grid', null, leftCol, rightCol);
  scroll.append(head, composerCard, grid);

  // ---------- Blob URL lifecycle (always revoke old URLs)
  function revokeShotBlob() {
    if (currentBlobUrl) {
      URL.revokeObjectURL(currentBlobUrl);
      currentBlobUrl = null;
    }
    loadedShotId = null;
  }

  async function loadShot(shotId) {
    if (!shotId) {
      shotReqSeq++;
      revokeShotBlob();
      shotImg.hidden = true;
      shotImg.removeAttribute('src');
      shotEmpty.hidden = false;
      setText(shotEmpty, 'Waiting for the first screenshot…');
      return;
    }
    if (shotId === loadedShotId && currentBlobUrl) {
      shotImg.hidden = false;
      shotEmpty.hidden = true;
      return;
    }
    const seq = ++shotReqSeq;
    const tok = getToken();
    const headers = {};
    if (tok) {
      headers.Authorization = `Bearer ${tok}`;
      headers['X-Sabha-Token'] = tok;
    }
    try {
      const res = await fetch(`/api/skydive/shots/${enc(shotId)}.jpg`, { headers });
      if (seq !== shotReqSeq) return;
      if (!res.ok) {
        revokeShotBlob();
        shotImg.hidden = true;
        shotImg.removeAttribute('src');
        shotEmpty.hidden = false;
        setText(shotEmpty, res.status === 404 ? 'Screenshot expired from memory.' : `Could not load screenshot (HTTP ${res.status}).`);
        return;
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      if (seq !== shotReqSeq) {
        URL.revokeObjectURL(url);
        return;
      }
      const prev = currentBlobUrl;
      currentBlobUrl = url;
      loadedShotId = shotId;
      shotImg.src = url;
      shotImg.hidden = false;
      shotEmpty.hidden = true;
      if (prev) URL.revokeObjectURL(prev);
    } catch {
      if (seq !== shotReqSeq) return;
      shotEmpty.hidden = false;
      setText(shotEmpty, 'Could not fetch screenshot.');
    }
  }

  function refreshShot() {
    if (!selectedId) {
      setText(shotBadge, '');
      setText(shotPageTitle, '');
      setText(shotPageUrl, '');
      shotResetBtn.hidden = true;
      loadShot(null);
      return;
    }
    const usePinned = pinnedShot && pinnedShot.taskId === selectedId;
    const info = usePinned ? pinnedShot : latestShotByTask.get(selectedId);
    shotResetBtn.hidden = !usePinned;
    if (!info) {
      setText(shotBadge, '');
      setText(shotPageTitle, '');
      setText(shotPageUrl, '');
      loadShot(null);
      return;
    }
    setText(shotBadge, usePinned ? `Step #${info.n}` : (info.n ? `Latest · Step #${info.n}` : 'Latest'));
    setText(shotPageTitle, info.title || '');
    setText(shotPageUrl, info.url || '');
    loadShot(info.shot_id || null);
  }

  // ---------- Helpers
  function selectedTask() {
    return tasks.find((t) => t.id === selectedId) || null;
  }

  function upsertTask(task) {
    if (!task || !task.id) return;
    const idx = tasks.findIndex((t) => t.id === task.id);
    if (idx >= 0) tasks[idx] = Object.assign({}, tasks[idx], task);
    else tasks.unshift(task);
    if (task.state === 'running' || task.state === 'waiting_user') runningId = task.id;
    else if (runningId === task.id && !ACTIVE_STATES.has(task.state)) runningId = null;
    if (!ACTIVE_STATES.has(task.state)) {
      for (const [aid, ap] of Array.from(approvals.entries())) {
        if (ap.task === task.id) approvals.delete(aid);
      }
    }
    if (!selectedId) selectedId = task.id;
  }

  // The hub keeps each task's steps (GET /api/skydive/tasks/{id} -> log); replaying them through onEvent fills
  // the feed after a page reload. Live events for the same step number simply overwrite the replayed ones.
  async function loadLog(taskId) {
    if (!taskId || logLoaded.has(taskId)) return;
    logLoaded.add(taskId);
    let data;
    try {
      data = await get(`/api/skydive/tasks/${enc(taskId)}`);
    } catch {
      logLoaded.delete(taskId);
      return;
    }
    if (data && data.id) upsertTask(Object.assign({}, data, { log: undefined }));
    for (const e of (data && Array.isArray(data.log) ? data.log : [])) {
      if (e && (e.kind === 'skydive.step' || e.kind === 'skydive.action')) {
        onEvent({ type: e.kind, data: Object.assign({}, e, { task: taskId }) });
      }
    }
    if (taskId === selectedId) paintAll();
  }

  // ---------- Actions (REST)
  async function fetchState() {
    const lgen = linkGen;
    const tgen = taskGen;
    let data;
    try {
      data = await get('/api/skydive/state');
    } catch {
      return;
    }
    loadedOnce = true;
    if (linkGen === lgen) connected = Boolean(data && data.connected);
    modelInfo = (data && data.model) || null;
    if (taskGen === tgen) {
      runningId = (data && data.running) || null;
      if (Array.isArray(data && data.tasks)) {
        tasks = data.tasks.slice();
        if (selectedId && !tasks.some((t) => t.id === selectedId)) selectedId = null;
        if (!selectedId && tasks.length) selectedId = runningId || tasks[0].id;
      }
    }
    if (selectedId) loadLog(selectedId);
    if (Array.isArray(data && data.approvals)) {
      approvals.clear();
      for (const ap of data.approvals) {
        if (ap && ap.id && !isApprovalResolved(ap)) approvals.set(ap.id, ap);
      }
    }
    paintAll();
  }

  async function submitTask() {
    const text = taskInput.value.trim();
    if (!text) { taskInput.focus(); return; }
    submitBtn.disabled = true;
    try {
      const task = await post('/api/skydive/tasks', { text });
      taskInput.value = '';
      if (task && task.id) {
        taskGen++;
        upsertTask(task);
        selectedId = task.id;
        pinnedShot = null;
      }
      paintAll();
      toast('Task queued', { tone: 'mint', sub: truncate(text, 70) });
    } catch (e) {
      toast('Could not start task', { tone: 'coral', sub: e.message });
    } finally {
      submitBtn.disabled = false;
    }
  }

  async function sendMessage(inputEl, btnEl) {
    const t = selectedTask();
    if (!t) return;
    const text = inputEl.value.trim();
    if (!text) { inputEl.focus(); return; }
    btnEl.disabled = true;
    try {
      const updated = await post(`/api/skydive/tasks/${enc(t.id)}/message`, { text });
      inputEl.value = '';
      if (updated && updated.id) upsertTask(updated);
      paintDetail();
      toast('Message sent', { tone: 'mint', sub: truncate(text, 70) });
    } catch (e) {
      toast('Could not send message', { tone: 'coral', sub: e.message });
    } finally {
      btnEl.disabled = false;
    }
  }

  async function stopSelected() {
    const t = selectedTask();
    if (!t) return;
    dtStopBtn.disabled = true;
    try {
      await post(`/api/skydive/tasks/${enc(t.id)}/stop`, {});
      toast('Stop requested', { tone: 'sun', sub: truncate(t.text, 60) });
      fetchState();
    } catch (e) {
      toast('Stop failed', { tone: 'coral', sub: e.message });
    } finally {
      dtStopBtn.disabled = false;
    }
  }

  async function stopAll() {
    stopAllBtn.disabled = true;
    try {
      await post('/api/skydive/stop', {});
      toast('STOP sent to Skydive', { tone: 'coral', sub: 'All tasks stopping; laptop STOP latched' });
      fetchState();
    } catch (e) {
      toast('STOP failed', { tone: 'coral', sub: e.message });
    } finally {
      stopAllBtn.disabled = false;
    }
  }

  // ---------- Rendering
  function paintHeader() {
    linkPill.classList.toggle('on', connected);
    linkPill.classList.toggle('off', !connected);
    setText(linkLabel, connected ? 'Laptop connected' : 'Laptop not connected');
    linkHint.hidden = connected;
    if (modelInfo && modelInfo.name) {
      modelChip.hidden = false;
      const loading = modelInfo.state === 'loading' || modelInfo.state === 'down';
      setText(modelChip, loading ? `${modelInfo.name} (${modelInfo.state === 'down' ? 'not running' : 'loading'})` : modelInfo.name);
      modelChip.title = modelInfo.base_url || modelInfo.name;
    } else {
      modelChip.hidden = true;
    }
    const anyActive = tasks.some((t) => ACTIVE_STATES.has(t.state));
    stopAllBtn.classList.toggle('hot', anyActive);
  }

  function paintApprovals() {
    const now = Date.now() / 1000;
    const pending = [];
    for (const [id, ap] of Array.from(approvals.entries())) {
      if (isApprovalResolved(ap)) {
        approvals.delete(id);
        continue;
      }
      pending.push(ap);
    }
    approvalsWrap.hidden = pending.length === 0;
    if (!pending.length) {
      clear(approvalsWrap);
      return;
    }
    replace(approvalsWrap, pending.map((ap) => {
      const left = ap.expires ? Math.max(0, Math.round(Number(ap.expires) - now)) : null;
      return h('div.card.sk-ap-card', { role: 'status' },
        h('div.sk-ap-top', null,
          h('span.status.needs', null, 'Approval needed'),
          left != null ? h('span.mono.faint', null, `${left}s left`) : null),
        h('div.sk-ap-banner', null, 'Waiting for your approval on the laptop'),
        ap.target ? h('div.sk-ap-row', null, h('span.sk-ap-k', null, 'Target'), h('span.sk-ap-v', null, String(ap.target))) : null,
        ap.reason ? h('div.sk-ap-row', null, h('span.sk-ap-k', null, 'Why'), h('span.sk-ap-v', null, String(ap.reason))) : null,
        ap.url ? h('div.sk-ap-row', null, h('span.sk-ap-k', null, 'Page'), h('span.sk-ap-v.mono', null, truncate(String(ap.url), 120))) : null);
    }));
  }

  function paintTaskList() {
    setText(taskCount, tasks.length ? `${tasks.length}` : '');
    if (!tasks.length) {
      replace(taskListEl, h('div.empty-note', null, 'No tasks yet. Type one above to start.'));
      return;
    }
    replace(taskListEl, tasks.map((t) => {
      const [cls, lbl] = STATE_LABEL[t.state] || ['queued', t.state || 'queued'];
      const isSel = t.id === selectedId;
      const meta = [
        t.steps ? `${t.steps} step${t.steps === 1 ? '' : 's'}` : '',
        t.actions ? `${t.actions} action${t.actions === 1 ? '' : 's'}` : '',
        t.created ? fmtAgo(t.created) : '',
      ].filter(Boolean).join(' · ');
      return h('button', {
        type: 'button',
        class: 'sk-task-row' + (isSel ? ' on' : ''),
        'aria-current': isSel ? 'true' : null,
        onclick: () => {
          if (selectedId !== t.id) {
            selectedId = t.id;
            pinnedShot = null;
            paintTaskList();
            paintDetail();
            loadLog(t.id);
          }
        },
      },
      h('div.sk-task-top', null,
        h('span', { class: 'status ' + cls }, lbl),
        h('span.sk-task-when', null, meta)),
      h('div.sk-task-text', null, truncate(t.text || '', 140)));
    }));
  }

  function paintDetail() {
    const t = selectedTask();
    if (!t) {
      detailEmpty.hidden = false;
      detailWrap.hidden = true;
      refreshShot();
      return;
    }
    detailEmpty.hidden = true;
    detailWrap.hidden = false;

    const [cls, lbl] = STATE_LABEL[t.state] || ['queued', t.state || 'queued'];
    dtState.className = 'status ' + cls;
    setText(dtState, lbl);
    const metaBits = [
      t.source ? `via ${t.source}` : '',
      `${t.steps || 0} steps`,
      `${t.actions || 0} actions`,
      t.created ? fmtAgo(t.created) : '',
    ].filter(Boolean);
    setText(dtMeta, metaBits.join(' · '));
    setText(dtTitle, t.text || '');

    const isAct = ACTIVE_STATES.has(t.state);
    dtStopBtn.hidden = !isAct;

    // Outcome (answer or error/stopped)
    if (t.state === 'done' && t.answer) {
      dtResultBox.hidden = false;
      dtResultBox.className = 'sk-outcome ok';
      replace(dtResultBox, h('div.micro', null, 'Answer'), h('div.sk-outcome-body', null, t.answer));
    } else if ((t.state === 'failed' || t.state === 'stopped') && t.error) {
      dtResultBox.hidden = false;
      dtResultBox.className = 'sk-outcome ' + (t.state === 'failed' ? 'bad' : 'muted');
      replace(dtResultBox, h('div.micro', null, t.state === 'failed' ? 'Error' : 'Stopped'), h('div.sk-outcome-body', null, t.error));
    } else if (isAct && t.question && t.state !== 'waiting_user') {
      dtResultBox.hidden = false;
      dtResultBox.className = 'sk-outcome wait';
      replace(dtResultBox, h('div.micro', null, 'Status'), h('div.sk-outcome-body', null, t.question));
    } else {
      dtResultBox.hidden = true;
      clear(dtResultBox);
    }

    // Question box when waiting_user
    if (t.state === 'waiting_user') {
      askCard.hidden = false;
      setText(askText, t.question || 'Skydive needs your input to continue.');
    } else {
      askCard.hidden = true;
    }

    // Follow-up box while task runs (hidden when waiting_user since askCard handles the reply)
    followCard.hidden = !(t.state === 'running' || t.state === 'queued');

    refreshShot();
    paintSteps();
  }

  function paintSteps() {
    const t = selectedTask();
    if (!t) {
      clear(stepsFeed);
      setText(stepsCount, '');
      return;
    }
    const list = stepsByTask.get(t.id) || [];
    setText(stepsCount, list.length ? `${list.length}` : '');
    if (!list.length) {
      replace(stepsFeed, h('div.empty-note', null,
        ACTIVE_STATES.has(t.state) ? 'Waiting for the first step…' : 'No live steps recorded in this session.'));
      return;
    }
    replace(stepsFeed, list.map((s) => {
      const calls = Array.isArray(s.calls) ? s.calls : [];
      const sentences = calls.length ? calls.map(formatToolCall) : (s.action ? [formatToolCall(s.action)] : ['observing']);
      const res = s.result || null;
      const resStatus = res && res.status ? String(res.status) : '';
      const resTone = RESULT_TONE[resStatus] || 'muted';
      const isViewingShot = Boolean(
        s.shot_id && ((pinnedShot && pinnedShot.taskId === t.id && pinnedShot.shot_id === s.shot_id)
        || (!pinnedShot && latestShotByTask.get(t.id) && latestShotByTask.get(t.id).shot_id === s.shot_id))
      );

      return h('div', { class: 'sk-step' + (isViewingShot ? ' viewing' : '') },
        h('div.sk-step-top', null,
          h('span.sk-step-n.mono', null, `#${s.n}`),
          h('span.sk-step-call', null, sentences.join(' · ')),
          h('span.spacer'),
          resStatus ? h('span', { class: 'sk-res-pill ' + resTone }, resStatus) : null,
          s.model_s != null ? h('span.sk-step-lat.mono', null, `${s.model_s}s`) : null,
          s.shot_id ? h('button.btn.ghost.sm.sk-shot-btn', {
            type: 'button',
            title: 'Show screenshot from this step',
            onclick: () => {
              pinnedShot = { taskId: t.id, shot_id: s.shot_id, url: s.url || '', title: s.title || '', n: s.n };
              refreshShot();
              paintSteps();
            },
          }, icon('image', 13)) : null),
        (s.title || s.url) ? h('div.sk-step-page', null,
          s.title ? h('span.sk-step-ptitle', null, truncate(s.title, 70)) : null,
          s.url ? h('span.sk-step-purl.mono', null, truncate(s.url, 90)) : null) : null,
        res && (res.detail || res.error) ? h('div.sk-step-res', null,
          res.detail ? h('span', null, String(res.detail)) : null,
          res.error ? h('span.sk-step-err', null, ` (${res.error})`) : null) : null,
        s.thought ? h('details.sk-thought', null,
          h('summary', null, 'Thought'),
          h('pre.sk-thought-body', null, String(s.thought))) : null);
    }));
  }

  function paintAll() {
    paintHeader();
    paintApprovals();
    paintTaskList();
    paintDetail();
  }

  // ---------- WebSocket events (forwarded by main.js)
  function onEvent(ev) {
    if (!ev || !ev.type) return;
    const d = ev.data || {};

    if (ev.type === 'skydive.link') {
      linkGen++;
      connected = Boolean(d.connected);
      paintHeader();
      return;
    }

    if (ev.type === 'skydive.model') {
      if (modelInfo) modelInfo = { ...modelInfo, state: d.state || '' };
      paintHeader();
      return;
    }

    if (ev.type === 'skydive.task') {
      const task = d.task && d.task.id ? d.task : d;
      if (task && task.id) {
        taskGen++;
        upsertTask(task);
        paintHeader();
        paintApprovals();
        paintTaskList();
        if (task.id === selectedId) paintDetail();
      }
      return;
    }

    if (ev.type === 'skydive.step') {
      const tid = d.task;
      if (!tid) return;
      let list = stepsByTask.get(tid);
      if (!list) { list = []; stepsByTask.set(tid, list); }
      const entry = {
        n: d.n || list.length + 1,
        thought: d.thought || '',
        calls: Array.isArray(d.calls) ? d.calls : [],
        shot_id: d.shot_id || '',
        url: d.url || '',
        title: d.title || '',
        model_s: d.model_s != null ? d.model_s : null,
        action: null,
        result: null,
      };
      const existing = list.findIndex((x) => x.n === entry.n);
      // With chained actions (docs/SKYDIVE.md 3.5) a step's actions arrive before the step itself: keep them.
      if (existing >= 0) {
        const prev = list[existing];
        list[existing] = Object.assign(prev, entry, { action: prev.action || entry.action, result: prev.result || entry.result });
      }
      else list.push(entry);
      if (list.length > 200) list.splice(0, list.length - 200);
      if (entry.shot_id) {
        latestShotByTask.set(tid, { shot_id: entry.shot_id, url: entry.url, title: entry.title, n: entry.n });
      }
      if (!selectedId) selectedId = tid;
      if (tid === selectedId) {
        refreshShot();
        paintSteps();
      }
      return;
    }

    if (ev.type === 'skydive.action') {
      const tid = d.task;
      if (!tid) return;
      let list = stepsByTask.get(tid);
      if (!list) { list = []; stepsByTask.set(tid, list); }
      const step = list.find((x) => x.n === d.n);
      if (step) {
        step.action = d.action || step.action;
        step.result = d.result || null;
      } else {
        list.push({
          n: d.n || list.length + 1,
          thought: '',
          calls: [],
          shot_id: '',
          url: '',
          title: '',
          model_s: null,
          action: d.action || null,
          result: d.result || null,
        });
      }
      if (tid === selectedId) paintSteps();
      return;
    }

    if (ev.type === 'skydive.approval') {
      const ap = d.approval && d.approval.id ? d.approval : d;
      if (!ap || !ap.id) return;
      if (isApprovalResolved(ap)) approvals.delete(ap.id);
      else approvals.set(ap.id, ap);
      paintApprovals();
    }
  }

  function onReconnect() {
    if (active || loadedOnce) fetchState();
  }

  function setActive(on) {
    active = !!on;
    if (active) {
      fetchState();
      if (!tickTimer) {
        tickTimer = setInterval(() => {
          if (!active || document.hidden) return;
          if (approvals.size > 0) paintApprovals();
        }, 1000);
      }
    } else if (tickTimer) {
      clearInterval(tickTimer);
      tickTimer = 0;
    }
  }

  function toTop() {
    scroll.scrollTo({ top: 0, behavior: 'smooth' });
  }

  paintAll();
  return { el, setActive, onEvent, onReconnect, toTop };
}
