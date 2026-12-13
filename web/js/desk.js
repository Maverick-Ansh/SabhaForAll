// Desk (PROTOCOL.md sections 23 and 24): the drive (files the agents work on, mirrored to a private Hugging Face
// dataset) and desk jobs (agents working on those files for hours: they compute, check and build, and the hub
// re-runs every finding's query before it counts). Left: the drive. Right: a new job, or one job's report,
// findings with their proof, tasks and the files the agents built.
import { paintGuide } from './deskGuide.js';
import { h, icon, clear, setText, replace } from './dom.js';
import { get, post, del, api, getToken, enc } from './api.js';
import { renderInto } from './md.js';
import { toast } from './notify.js';
import { fmtBytes, fmtNum, fmtAgo, fmtDur, serverNow, truncate } from './format.js';
import { nav } from './nav.js';
import { listens, startListen, listenUrl, voiceStatus, voiceReady, openVoiceSettings } from './voice.js';

const CHUNK = 4 * 1024 * 1024;  // one request stays far below the tunnel's 100 MB cap
const LENGTHS = [[-1, 'Until done'], [0.5, '30 min'], [1, '1 h'], [2, '2 h'], [4, '4 h'], [8, '8 h'], [0, 'Until the session ends']];
const VERDICT = { verified: ['Verified', 'mint'], partial: ['Partly', 'sun'], unverified: ['Not verified', 'coral'] };
const KIND_ICON = { table: 'board', doc: 'file', other: 'file' };
const tokenQ = () => `token=${enc(getToken() || '')}`;

// "report.pdf" -> "report (2).pdf"
const numbered = (name, n) => {
  const dot = name.lastIndexOf('.');
  return dot > 0 ? `${name.slice(0, dot)} (${n})${name.slice(dot)}` : `${name} (${n})`;
};

// taken: names already on the drive (case-insensitive), so a known clash is renamed before any request.
async function uploadFile(file, onProgress, taken = new Set()) {
  let off = 0, last = null, name = file.name, n = 2;
  while (taken.has(name.toLowerCase()) && n < 50) name = numbered(file.name, n++);
  const upload = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  if (!file.size) throw new Error('This file is empty');
  while (off < file.size) {
    const blob = file.slice(off, off + CHUNK);
    const res = await fetch(`/api/drive/upload?name=${enc(name)}&upload=${upload}&offset=${off}&total=${file.size}`, {
      method: 'POST', body: blob, headers: { Authorization: `Bearer ${getToken()}`, 'Content-Type': 'application/octet-stream' } });
    const data = await res.json().catch(() => ({}));
    // A file of that name arrived meanwhile: keep both, as "name (2).ext", rather than make the owner rename it.
    if (res.status === 409 && off === 0 && /already exists/.test(data.error || '') && n < 50) {
      name = numbered(file.name, n++);
      continue;
    }
    if (!res.ok) throw new Error(data.error || `${res.status}`);
    off += blob.size;
    last = data;
    onProgress(off / file.size);
  }
  if (last && name !== file.name) last.renamed = last.name;
  return last;
}

function metaOf(f) {
  const bits = [];
  for (const t of f.tables || []) bits.push(`${fmtNum(t.rows)} rows × ${t.cols}${(f.tables.length > 1 && t.sheet) ? ' · ' + t.sheet : ''}`);
  if (f.pages) bits.push(`${f.pages} ${f.pages === 1 ? 'page' : 'pages'}`);
  bits.push(fmtBytes(f.size || 0));
  return bits.slice(0, 3).join(' · ');
}

export function createDesk() {
  let active = false, timer = 0, data = null, openId = null, detail = null, pane = 'report', filter = 'all';
  const uploads = new Map();  // name -> {pct, err}
  const el = h('section.view.desk');
  const scroll = h('div.dk-scroll');
  el.append(scroll);

  // ---------- header
  const head = h('header.dk-head', null,
    h('div.dk-title', null, h('h1', null, 'Desk'),
      h('p', null, 'Review a collection of documents or ask agents to investigate your data.')));

  // ---------- the drive
  const fileInput = h('input', { type: 'file', multiple: true, hidden: true, onchange: () => { addFiles(fileInput.files); fileInput.value = ''; } });
  const drop = h('div.dk-drop', { tabindex: 0, role: 'button', 'aria-label': 'Add files',
    onclick: () => fileInput.click(), onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); } },
    ondragover: (e) => { e.preventDefault(); drop.classList.add('over'); },
    ondragleave: () => drop.classList.remove('over'),
    ondrop: (e) => { e.preventDefault(); drop.classList.remove('over'); addFiles(e.dataTransfer.files); } },
    h('div.dk-drop-ic', null, icon('up', 20, 1.8)),
    h('div.dk-drop-t', null, 'Drop files here, or choose'),
    h('div.dk-drop-s', null, 'Excel (a million rows is fine), CSV, PDF, Word, PowerPoint, JSON, Parquet, text'),
    fileInput);
  const cloud = h('div.dk-cloud');
  const fileList = h('div.dk-files');
  const driveCard = h('div.card.dk-drive', null,
    h('div.dk-sec-h', null, h('h2', null, 'Library'), h('span.dk-sec-n')),
    drop, fileList, cloud);

  const batch = h('div.dk-hint', { role: 'status' });
  const findFile = h('input.input', { type: 'search', placeholder: 'Find a job or file', 'aria-label': 'Find a job or file', oninput: paintDrive });
  fileList.before(batch, findFile);
  let uploading = false, drawTimer;
  function scheduleDrive() {
    if (!drawTimer) drawTimer = setTimeout(() => { drawTimer = null; paintDrive(); }, 180);
  }

  async function addFiles(list) {
    const files = Array.from(list || []);
    if (!files.length) return;
    if (uploading) return toast('Wait for this upload to finish', { tone: 'sun' });
    uploading = true;
    const queue = files.map((file, i) => ({ file, i, pct: 0, err: '' }));
    uploads.clear();
    for (const item of queue) uploads.set(item.i, item);
    let done = 0, failed = 0;
    const renamed = [];
    const taken = new Set((data?.drive.files || []).map(f => f.name.toLowerCase()));
    const update = () => setText(batch, `${done} of ${files.length} uploaded · ${failed} failed · ${queue.length} queued`);
    update();
    async function send() {
      while (queue.length) {
        const item = queue.shift();
        try {
          const res = await uploadFile(item.file, p => { item.pct = p; scheduleDrive(); }, taken);
          if (res?.name) taken.add(res.name.toLowerCase());
          if (res?.renamed) renamed.push(res.renamed);
          uploads.delete(item.i);
          done++;
        } catch (e) {
          item.err = String(e.message || e);
          failed++;
        }
        update();
        scheduleDrive();
      }
    }
    await Promise.all([send(), send(), send()]);
    uploading = false;
    toast(`${done} uploaded · ${failed} failed`, { tone: failed ? 'sun' : 'mint',
      sub: renamed.length ? `Kept both copies of ${renamed.length === 1 ? 'a file' : renamed.length + ' files'} already here: ${renamed.slice(0, 3).join(', ')}${renamed.length > 3 ? '…' : ''}` : '' });
    refresh();
  }

  function paintCloud(sync) {
    clear(cloud);
    if (!sync) return;
    const syncBtn = h('button.btn.sm', { onclick: async () => {
      syncBtn.disabled = true;
      try {
        const r = await post('/api/drive/sync');
        toast(r.sync && r.sync.linked ? `Cloud copy linked: ${r.sync.repo}` : 'Not linked', { tone: r.sync && r.sync.linked ? 'mint' : 'sun',
          sub: r.pulled && r.pulled.length ? `${r.pulled.length} files pulled from the cloud` : (r.sync && r.sync.error) || '' });
      } catch (e) { toast('Sync failed', { tone: 'coral', sub: e.message }); }
      syncBtn.disabled = false; refresh();
    } }, icon('refresh', 13), 'Sync');
    if (sync.linked) {
      cloud.append(h('span.dk-cloud-ok', null, icon('check', 12), 'Cloud copy: ', h('b', null, sync.repo), ' (private Hugging Face dataset)'), syncBtn);
    } else if (sync.has_token) {
      cloud.append(h('span', null, 'Cloud copy ready to link (your Hugging Face token).'), syncBtn);
    } else {
      cloud.append(h('span.dk-cloud-off', null, 'Files stay on this box. For a cloud copy that outlives it, add a Hugging Face token with ', h('b', null, 'write'), ' access (Kaggle secret HF_TOKEN, or your profile).'));
    }
    if (sync.error) cloud.append(h('div.dk-cloud-err', null, sync.error));
  }

  function fileRow(f) {
    const busy = f.status === 'new' || f.status === 'ingesting';
    const state = busy ? h('span.dk-st.busy', null, h('i'), 'loading') : f.status === 'failed' ? h('span.dk-st.bad', { title: f.error }, 'failed') : null;
    return h('div.dk-file', { class: f.status === 'failed' ? 'failed' : '' },
      h('span.dk-file-ic', { class: f.kind }, icon(KIND_ICON[f.kind] || 'file', 15, 1.7)),
      h('div.dk-file-b', null,
        h('div.dk-file-n', { title: f.name }, f.name),
        h('div.dk-file-m', null, f.status === 'failed' ? truncate(f.error || 'could not read it', 90) : metaOf(f),
          f.warning ? h('span.dk-tag.dk-issue', { title: f.warning }, 'Check original') : null,
          f.source === 'kaggle' ? h('span.dk-tag', null, 'Kaggle input') : null,
          f.synced ? h('span.dk-tag.ok', { title: 'Saved in your cloud copy' }, 'cloud') : null)),
      state,
      h('div.dk-file-a', null,
        (f.tables || []).length ? h('button.btn.ghost.sm.icon', { title: 'Preview rows', 'aria-label': 'Preview', onclick: () => preview(f) }, icon('eye', 14)) : null,
        h('a.btn.ghost.sm.icon', { title: 'Download', 'aria-label': 'Download', href: `/api/drive/file/${enc(f.name)}?${tokenQ()}` }, icon('down', 14)),
        f.source !== 'kaggle' ? h('button.btn.ghost.sm.icon.danger', { title: 'Remove', 'aria-label': 'Remove', onclick: async () => {
          if (!confirm(`Remove ${f.name} from the drive${f.synced ? ' and its cloud copy' : ''}?`)) return;
          try { await del(`/api/drive/file/${enc(f.name)}`); refresh(); } catch (e) { toast('Could not remove', { tone: 'coral', sub: e.message }); }
        } }, icon('trash', 14)) : null));
  }

  function paintDrive() {
    if (!data) return;
    const files = data.drive.files || [];
    setText(driveCard.querySelector('.dk-sec-n'), files.length ? `${files.length} · ${fmtBytes(data.drive.bytes || 0)}` : '');
    paintCloud(data.drive.sync);
    const rows = [];
    for (const u of uploads.values()) {
      const name = u.file.name;
      rows.push(h('div.dk-file.up', null, h('span.dk-file-ic', null, icon('up', 15)),
        h('div.dk-file-b', null, h('div.dk-file-n', null, name),
          u.err ? h('div.dk-file-m.bad', null, u.err, !uploading ? h('button.btn.sm', { onclick: () => addFiles([...uploads.values()].map(x => x.file)) }, 'Retry failed') : null) : h('div.dk-bar', null, h('i', { style: { width: `${Math.round(u.pct * 100)}%` } })))));
    }
    paintTree(rows);
  }

  // ---------- the library: Jobs and Files, each by day; a day's files by kind. Folds remember their state.
  let folds = {};
  try { folds = JSON.parse(localStorage.getItem('sabha.desk.folds') || '{}'); } catch { /* private mode */ }
  const dayOf = (ts) => { const d = new Date((ts || 0) * 1000); return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`; };
  function dayLabel(ts) {
    const d = new Date((ts || 0) * 1000), today = new Date(serverNow() * 1000);
    const days = Math.round((new Date(today.toDateString()) - new Date(d.toDateString())) / 864e5);
    if (days <= 0) return 'Today';
    if (days === 1) return 'Yesterday';
    if (days < 7) return d.toLocaleDateString(undefined, { weekday: 'long' });
    return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: d.getFullYear() === today.getFullYear() ? undefined : 'numeric' });
  }
  function byDay(items, ts) {
    const out = new Map();
    for (const it of [...items].sort((a, b) => (ts(b) || 0) - (ts(a) || 0))) {
      const k = dayOf(ts(it));
      if (!out.has(k)) out.set(k, { key: k, label: dayLabel(ts(it)), items: [] });
      out.get(k).items.push(it);
    }
    return [...out.values()];
  }
  function fold(key, label, count, body, open) {
    const isOpen = findFile.value.trim() ? true : (key in folds ? folds[key] : open);
    const d = h('details.dk-fold', { open: isOpen },
      h('summary', { onclick: () => { folds[key] = !d.open; try { localStorage.setItem('sabha.desk.folds', JSON.stringify(folds)); } catch { /* ignore */ } } },
        icon('chev-right', 12, 2), h('span.dk-fold-t', null, label), h('span.dk-fold-n', null, String(count))),
      h('div.dk-fold-b', null, body));
    return d;
  }
  const jobRow = (j) => h('button.dk-node', { type: 'button', 'aria-current': String(j.id === openId), title: j.title, onclick: () => openJob(j.id) },
    h('span.dk-dot', { class: j.status }), h('span.dk-node-t', null, j.title),
    h('span.dk-node-m', null, new Date((j.created || 0) * 1000).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })));
  const KINDS = [['doc', 'Documents'], ['table', 'Spreadsheets & data'], ['other', 'Other']];
  let treeSig = '';
  function paintTree(uploadRows) {
    const q = findFile.value.trim().toLowerCase();
    const jobs = (data.jobs || []).filter(j => !q || (j.title || '').toLowerCase().includes(q));
    const files = (data.drive.files || []).filter(f => !q || f.name.toLowerCase().includes(q));
    const sig = JSON.stringify([q, openId, uploadRows.length ? Math.random() : 0, jobs.map(j => [j.id, j.status, j.title]), files.map(f => [f.name, f.status, f.synced])]);
    if (sig === treeSig) return;
    treeSig = sig;
    const jobDays = byDay(jobs, j => j.created);
    const fileDays = byDay(files, f => f.added || f.mtime);
    const kinds = (list) => {
      const groups = KINDS.map(([k, label]) => [k, label, list.filter(f => (KINDS.some(x => x[0] === f.kind) ? f.kind : 'other') === k)]).filter(g => g[2].length);
      return groups.length > 1 ? groups.map(([k, label, fs], i) => fold(`files:${list.day}:${k}`, label, fs.length, fs.map(fileRow), i === 0)) : list.map(fileRow);
    };
    replace(fileList,
      fold('jobs', 'Jobs', jobs.length, jobDays.length
        ? jobDays.map((d, i) => fold('jobs:' + d.key, d.label, d.items.length, d.items.map(jobRow), i === 0))
        : h('div.dk-empty', null, q ? 'No matching jobs.' : 'No jobs yet. Start one on the right.'), true),
      fold('files', 'Files', files.length, [...uploadRows, ...(fileDays.length
        ? fileDays.map((d, i) => { d.items.day = d.key; return fold('files:' + d.key, d.label, d.items.length, kinds(d.items), i === 0); })
        : [h('div.dk-empty', null, q ? 'No matching files.' : 'No files yet.')])], true));
  }

  async function preview(f) {
    const t = (f.tables || [])[0];
    if (!t) return;
    const close = () => { overlay.remove(); modal.remove(); };
    const body = h('div.dk-prev-b', null, h('div.dk-empty', null, 'Loading…'));
    const tabs = (f.tables || []).length > 1 ? h('div.seg.dk-prev-tabs', null, f.tables.map((x) => h('button', { 'aria-pressed': String(x === t), onclick: (e) => {
      for (const b of e.target.parentNode.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b === e.target));
      load(x);
    } }, x.sheet || x.name))) : null;
    const overlay = h('div.overlay', { onclick: close });
    const modal = h('div.modal.dk-prev', { role: 'dialog', 'aria-label': 'Preview' },
      h('div.modal-head', null, h('div.modal-title', null, f.name), h('button.btn.ghost.icon', { 'aria-label': 'Close', onclick: close }, icon('x', 16))),
      tabs, body);
    document.body.append(overlay, modal);
    async function load(tb) {
      replace(body, h('div.dk-empty', null, 'Loading…'));
      try {
        const r = await get(`/api/drive/table/${enc(tb.name)}?limit=60`);
        replace(body, h('div.dk-prev-n', null, `table `, h('code', null, tb.name), ` · ${fmtNum(tb.rows)} rows · showing ${r.rows.length}`), resultTable(r, 'dk-prev-t'));
      } catch (e) { replace(body, h('div.dk-empty', null, e.message)); }
    }
    load(t);
  }

  // ---------- jobs
  const right = h('div.dk-right');
  const compSlot = h('div.dk-comp-slot');
  let draftGoal = '', draftHours = -1, draftWorkers = 3, lastReadyKey = '';
  let draftNote = '', lastJobSig = '';

  let mode = '', synthesis = false, query = '', fileKind = '';
  const excluded = new Set();
  function composer() {
    const all = data?.drive.files || [];
    const docs = all.filter(f => f.kind === 'doc');
    const review = mode ? mode === 'review' : docs.length > 0 || !all.length;
    const limit = review ? 500 : 200;
    const ready = all.filter(f => f.status === 'ready' && (!review || ['table', 'doc'].includes(f.kind)));
    const picked = new Set(ready.filter(f => !excluded.has(f.name)).map(f => f.name));
    const goal = h('textarea.textarea.dk-goal', {
      rows: 3, 'aria-label': 'Job goal',
      placeholder: review ? 'Optional focus, e.g. renewal dates, payment terms or risks' : 'What should the agents investigate or build?',
      oninput: () => { draftGoal = goal.value; },
    });
    goal.value = draftGoal;
    const count = h('span.dk-hint', { role: 'status' });
    const chips = h('div.dk-chips');
    const search = h('input.input', { type: 'search', placeholder: 'Filter sources by name', 'aria-label': 'Filter sources', value: query,
      oninput: () => { query = search.value; render(); } });
    const kinds = h('select.input', { 'aria-label': 'Select file type', onchange: () => { fileKind = kinds.value; render(); } },
      [['', 'All types'], ['doc', 'Documents'], ['table', 'Spreadsheets & data']].map(([v, label]) =>
        h('option', { value: v, selected: fileKind === v }, label)));
    const shown = () => ready.filter(f => (!fileKind || f.kind === fileKind) && f.name.toLowerCase().includes(query.toLowerCase()));
    function select(name, on) {
      if (on) { picked.add(name); excluded.delete(name); }
      else { picked.delete(name); excluded.add(name); }
    }
    function update() {
      setText(count, `${picked.size} of ${ready.length} selected · ${limit} max`);
      start.disabled = !picked.size || picked.size > limit;
    }
    function render() {
      const matches = shown();
      replace(chips, matches.map(f => {
        const b = h('button.dk-chip', { 'aria-pressed': String(picked.has(f.name)), title: f.name, onclick: () => {
          select(f.name, !picked.has(f.name));
          b.setAttribute('aria-pressed', String(picked.has(f.name)));
          update();
        } }, icon(KIND_ICON[f.kind] || 'file', 12), truncate(f.name, 34));
        return b;
      }));
      if (!matches.length) chips.append(h('div.dk-hint', null, 'No files match these filters.'));
      update();
    }
    function bulk(on) {
      for (const f of shown()) {
        if (on && picked.size >= limit) break;
        select(f.name, on);
      }
      render();
    }
    const seg = (items, cur, set) => {
      const s = h('div.seg', null, items.map(([v, label]) => h('button', { 'aria-pressed': String(v === cur), onclick: (e) => {
        for (const b of s.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b === e.currentTarget));
        set(v);
      } }, label)));
      return s;
    };
    const start = h('button.btn.brand.dk-start', { onclick: async () => {
      if (!picked.size) { toast('Pick at least one file', { tone: 'sun' }); return; }
      if (uploading) return toast('Wait for the batch to finish uploading', { tone: 'sun' });
      start.disabled = true;
      try {
        const j = await post('/api/desk/jobs', { mode: review ? 'review' : 'analysis', synthesis, goal: goal.value.trim(), files: [...picked], hours: review ? 1 : Math.max(draftHours, 0), until_done: !review && draftHours === -1, workers: draftWorkers });
        draftGoal = '';
        toast('The desk is at work', { tone: 'mint', sub: j.title });
        openJob(j.id);
      } catch (e) { toast('Could not start', { tone: 'coral', sub: e.message }); }
      start.disabled = false;
    } }, icon('play', 13), review ? 'Review files' : 'Start working');
    render();
    const pending = all.filter(f => ['new', 'ingesting'].includes(f.status)).length;
    const failed = all.filter(f => f.status === 'failed').length;
    return h('div.card.dk-new', null,
      h('div.dk-sec-h', null, h('h2', null, 'New job')),
      seg([['review', 'Review files'], ['analysis', 'Analyze & build']], review ? 'review' : 'analysis', v => {
        mode = v;
        replace(compSlot, composer());
      }),
      h('p.dk-hint', null, review ? 'Review up to 500 files. Find key passages and deadlines, then check sheets for repeated rows and missing values.' :
        'Agents investigate your files with SQL and Python, verify findings and build deliverables.'),
      goal,
      review ? h('label.dk-opt', null, h('input', { type: 'checkbox', checked: synthesis, onchange: e => { synthesis = e.target.checked; } }),
        'Ask the configured model to compare excerpts. Model usage may incur costs.') : null,
      pending || failed ? h('p.dk-hint', null, `${pending} loading · ${failed} failed. Only selected, ready files will be included.`) : null,
      ready.length ? h('div.dk-field', null,
        h('div.dk-tools', null, count, h('button.btn.sm', { onclick: () => bulk(true) }, 'Select shown'),
          h('button.btn.sm', { onclick: () => bulk(false) }, 'Clear shown')), h('div.dk-tools', null, search, kinds), chips) :
        h('p.dk-hint', null, review ? 'Add documents or spreadsheets to begin.' : 'Add a file to begin.'),
      review ? null : h('div.dk-field.row', null,
        h('div', null, h('label', null, 'How long'), seg(LENGTHS, draftHours, v => { draftHours = v; })),
        h('div', null, h('label', null, 'Agents'), seg([[1, '1'], [2, '2'], [3, '3'], [4, '4']], draftWorkers, v => { draftWorkers = v; }))),
      h('div.dk-new-foot', null, h('span.dk-hint', null, review ? 'Local extraction · CSV and JSON included' : 'Findings include reproducible evidence.'), start));
  }

  function statusPill(j) {
    const live = j.status === 'running' || j.status === 'finishing';
    return h('span.dk-pill', { class: j.status }, live ? h('i') : null, live ? (j.phase || j.status) : j.status);
  }

  function paintRight() {
    el.classList.toggle('dk-reading', Boolean(openId && detail?.job.mode === 'review'));
    if (openId) { paintJob(); return; }
    const readyKey = ((data && data.drive && data.drive.files) || []).map(f => f.name + ':' + f.status).join('|');
    if (right.firstChild !== compSlot || right.children.length > 1) replace(right, compSlot);
    if (!compSlot.firstChild || (readyKey !== lastReadyKey && !compSlot.contains(document.activeElement))) {
      lastReadyKey = readyKey;
      replace(compSlot, composer());
    }
  }

  // ---------- one job
  const jobEl = h('div.dk-jobview');

  function paintJob(force = false) {
    if (!detail || detail.job.id !== openId) { replace(right, h('div.dk-empty', null, 'Loading…')); return; }
    const sig = JSON.stringify([pane, filter, detail.job.status, detail.job.phase, detail.job.wave, detail.job.next, detail.job.error,
      detail.job.stats, (detail.report || '').length, (detail.findings || []).length, (detail.tasks || []).length, (detail.artifacts || []).length]);
    const activeInNote = jobEl.contains(document.activeElement) && document.activeElement && document.activeElement.classList.contains('dk-note');
    if (!force && sig === lastJobSig && right.firstChild === jobEl) return;
    if (!force && (activeInNote || jobEl.querySelector('.dk-tools:focus-within'))) return;  // never wipe what the owner is actively typing
    lastJobSig = sig;
    const j = detail.job, s = j.stats || {};
    const live = j.status === 'running' || j.status === 'finishing';
    const left = live && j.ends_at ? Math.max(0, j.ends_at - serverNow()) : 0;
    const note = h('input.input.dk-note', { placeholder: live ? 'Tell the agents something, or ask a question: it becomes their next task' : 'Ask a follow-up: the job resumes for 30 minutes to answer it',
      oninput: () => { draftNote = note.value; },
      onkeydown: async (e) => {
        if (e.key !== 'Enter' || !note.value.trim()) return;
        const text = note.value.trim(); note.value = ''; draftNote = '';
        try { await post(`/api/desk/jobs/${enc(j.id)}/note`, { text }); toast('Sent to the desk', { tone: 'mint' }); load(); } catch (er) { toast('Not sent', { tone: 'coral', sub: er.message }); }
      } });
    note.value = draftNote;
    const review = j.mode === 'review';
    if (pane === 'guide' && (!review || j.status !== 'finished')) pane = 'report';
    const route = '#/desk/' + j.id + (pane === 'guide' ? '/guide' : '');
    // A tab the owner picked is a step Back can undo; a repaint from polling only corrects the address.
    if (location.hash.startsWith('#/desk/') && location.hash !== route) history[force ? 'pushState' : 'replaceState'](null, '', route);
    const actions = review && !live && j.status === 'finished' ? [] : live ? [
      !review && j.status === 'running' ? h('button.btn.sm', { onclick: () => stop('finish'), title: 'Start no new tasks; let running ones finish, then write the final report' }, icon('check', 13), 'Finish') : null,
      h('button.btn.sm.danger', { onclick: () => stop('now') }, icon('stop', 12), 'Stop now'),
    ] : [h('button.btn.sm', { onclick: async () => { try { await post(`/api/desk/jobs/${enc(j.id)}/resume`, review ? { hours: 1 } : { until_done: true }); load(); } catch (e) { toast('Could not resume', { tone: 'coral', sub: e.message }); } } }, icon('play', 12), review ? 'Resume review' : 'Keep going until done')];
    const mean = detail.rewards && detail.rewards.mean != null ? Math.round(detail.rewards.mean * 100) : null;
    const sheetCount = review ? sheetRows().length : 0;
    const tabs = review ? [['report', 'Brief'], ...(j.status === 'finished' ? [['guide', 'Review guide']] : []), ['sources', `Sources ${detail.sources.length}`],
      ...(sheetCount ? [['sheets', 'Sheets ' + sheetCount]] : []),
      ['files', 'Files ' + detail.artifacts.length]] : [['report', 'Report'], ['findings', `Findings ${s.findings || 0}`], ['tasks', `Tasks ${s.tasks || 0}`], ['files', `Files ${s.artifacts || 0}`]];
    const seg = h('div.seg.dk-tabs', null, tabs.map(([k, label]) => h('button', { 'aria-pressed': String(k === pane), onclick: () => { guidePreset = {}; pane = k; paintJob(true); } }, label)));
    const body = h('div.dk-pane');
    if (pane === 'report') paintReport(body);
    else if (pane === 'guide') paintGuide(body, detail, guidePreset);
    else if (pane === 'sheets') paintSheets(body);
    else if (pane === 'sources') paintSources(body);
    else if (pane === 'findings') paintFindings(body);
    else if (pane === 'tasks') paintTasks(body);
    else paintFiles(body);
    replace(jobEl,
      h('div.dk-jv-top', null, h('button.btn.ghost.sm', { onclick: () => openJob(null) }, '‹ All jobs'), h('span.spacer'),
        h('a.btn.ghost.sm', { href: `/api/desk/jobs/${enc(j.id)}/export?${tokenQ()}`, title: 'Report, findings with proof, tasks and every built file' }, icon('down', 13), 'Export'),
        ...actions),
      h('div.card.dk-jv-head', null,
        h('div.dk-jv-row', null, statusPill(j), live && left && !review ? h('span.dk-jv-left', null, j.until_done ? 'until done' : `${fmtDur(left, true)} left`) : null,
          j.wave ? h('span.dk-jv-left', null, `wave ${j.wave}`) : null),
        h('h2.dk-jv-t', null, j.goal && j.goal.startsWith(j.title) ? j.goal : j.title),
        j.goal && !j.goal.startsWith(j.title) ? h('p.dk-jv-goal', null, j.goal) : null,
        review ? reviewSummary(s, live) :
        h('div.dk-stats', null,
          stat(s.verified || 0, 'verified', 'mint'), stat(s.partial || 0, 'partly', 'sun'), stat(s.unverified || 0, 'not verified', 'coral'),
          stat(`${s.done || 0}/${s.tasks || 0}`, 'tasks done'), stat(s.artifacts || 0, 'files built'),
          mean != null ? stat(`${mean}%`, 'proof score', null, 'Mean task reward: how much of what the agents claimed the hub could reproduce') : null),
        review && !live && s.model_batches?.attempted ? h('p.dk-hint', null,
          `${s.model_batches.accepted} of ${s.model_batches.attempted} groups returned usable evidence. `,
          s.readable > 200 ? 'Large reviews show selected passages from each group. Search the guide for other matches. ' : '',
          s.model_batches.lead_observations === 0 ? 'No lead summary passed the source checks.' : '') : null,
        j.next ? h('div.dk-next', null, h('b', null, 'Now: '), j.next) : null,
        j.error ? h('div.dk-cloud-err', null, j.error) : null,
        review ? (!live && j.synthesis && !s.observations ? h('p.dk-hint', null, 'No model observations available. Showing source excerpts.') : null) : note),
      seg, body);
    if (right.firstChild !== jobEl) replace(right, jobEl);
  }

  let guidePreset = {};
  function guideFor(source = '', kind = '', query = '') {
    guidePreset = { source, kind, query };
    visit('guide');
  }

  let sheetQuery = '', sheetSort = 'repeats', descending = true;
  function sheetRows() {
    return (detail.sources || []).flatMap(r => (r.audits || []).map(a => ({
      id: r.id, file: r.name, name: a.sheet, rows: a.rows, repeats: a.duplicates,
      missing: Object.values(a.missing).reduce((n, v) => n + v, 0),
    })));
  }

  function visit(target, query = '', filterBy = '') {
    sourceFilter = filterBy;
    sourceQuery = query;
    pane = target;
    paintJob(true);
    jobEl.querySelector('.dk-tabs')?.scrollIntoView({ block: 'start' });
  }

  function workbookLinks() {
    const books = (detail.artifacts || []).filter(a => /\.xlsx$/i.test(a.path));
    if (!books.length) return null;
    return h('div.dk-books', null, books.map(a => h('a.btn.sm', {
      href: `/api/desk/jobs/${enc(openId)}/file?path=${enc(a.path)}&${tokenQ()}`,
      title: 'Download ' + a.path + ' · ' + fmtBytes(a.bytes),
    }, icon('down', 14), a.path.replace(/^out\//, ''))));
  }

  function reviewSummary(s, live) {
    const rows = sheetRows();
    const sum = key => rows.reduce((n, row) => n + row[key], 0);
    const flagged = detail.sources.filter(r => r.error || r.warning || r.blank).length;
    const metric = (n, label, action, tone = '') => h('button.dk-metric', {
      class: tone, onclick: action, type: 'button',
    }, h('b', null, n), h('span', null, label, icon('chev-right', 12)));
    return h('div.dk-overview', null,
      live ? h('progress.dk-progress', { max: s.tasks || 1, value: s.done || 0, 'aria-label': 'Files processed' }) : null,
      h('div.dk-metrics', null,
        metric(`${s.done || 0}/${s.tasks}`, 'Files processed', () => visit('sources')),
        rows.length ? [
          metric(sum('rows').toLocaleString(), 'Rows across ' + rows.length + ' sheets', () => visit('sheets')),
          ...[['repeats', 'Repeated rows'], ['missing', 'Missing cells']].map(([key, label]) =>
            metric(sum(key).toLocaleString(), label, () => { sheetSort = key; descending = true; sheetQuery = ''; visit('sheets'); })),
        ] : null,
        metric(fmtNum(flagged), 'Needs attention', () => visit('sources', '', 'Needs attention'), flagged ? 'warn' : '')),
      h('div.dk-result-foot', null,
        !live ? h('span.dk-hint', null, [`${s.readable || 0} distinct files`, `${s.duplicates || 0} duplicate files`,
          `${s.errors || 0} unreadable`].join(' · ')) : null, workbookLinks()));
  }

  function paintSheets(body) {
    const rows = sheetRows();
    const search = h('input.input', { type: 'search', value: sheetQuery, placeholder: 'Find a workbook or sheet',
      'aria-label': 'Find a workbook or sheet', oninput: () => { sheetQuery = search.value; draw(); } });
    const count = h('span.dk-hint', { role: 'status' });
    const fields = [['file', 'Workbook'], ['name', 'Sheet'], ['rows', 'Rows'], ['repeats', 'Repeated'], ['missing', 'Missing']];
    const table = h('table', { 'aria-label': 'Spreadsheet checks' });
    const headers = fields.map(([key, title]) => h('th', { scope: 'col' },
      h('button', { onclick: () => {
        descending = sheetSort === key ? !descending : !['name', 'file'].includes(key);
        sheetSort = key;
        draw();
      } }, title, h('span', { 'aria-hidden': 'true' }))));
    const tbody = h('tbody');
    table.append(h('thead', null, h('tr', null, headers)), tbody);
    function draw() {
      const q = sheetQuery.trim().toLowerCase();
      const visible = rows.filter(r => (r.file + ' ' + r.name).toLowerCase().includes(q));
      visible.sort((a, b) => {
        const x = a[sheetSort], y = b[sheetSort];
        return (descending ? -1 : 1) * (typeof x === 'number' ? x - y : x.localeCompare(y, undefined, { numeric: true }));
      });
      headers.forEach((th, i) => {
        const selected = fields[i][0] === sheetSort;
        th.setAttribute('aria-sort', selected ? descending ? 'descending' : 'ascending' : 'none');
        setText(th.querySelector('span'), selected ? descending ? ' ↓' : ' ↑' : '');
      });
      setText(count, `${visible.length} of ${rows.length} sheets`);
      replace(tbody, visible.map(r => h('tr', null,
        h('td', null, h('button.dk-book-link', { onclick: () => visit('sources', '[' + r.id + ']') }, r.file)),
        h('td', null, r.name), ...['rows', 'repeats', 'missing'].map(k =>
          h('td', { class: k !== 'rows' && r[k] ? 'dk-issue' : '' },
            k !== 'rows' && r[k] && detail.job.status === 'finished' ?
              h('button.dk-book-link', { title: 'Locate in original', onclick: () =>
                guideFor(r.id, k === 'repeats' ? 'Repeated row' : 'Missing value', r.name + '!') }, r[k].toLocaleString())
              : r[k].toLocaleString())))));
    }
    body.append(h('div.card.dk-audit', null, h('div.dk-tools', null, search, count),
      h('div.dk-audit-wrap', { tabindex: 0 }, table),
      h('p.dk-hint', null, 'Repeated rows count identical copies after the first on each sheet. Select a highlighted count to locate rows or cells.')));
    draw();
  }

  function stat(v, label, tone, title) {
    return h('div.dk-stat', { class: tone || '', title }, h('b', null, String(v)), h('span', null, label));
  }

  async function stop(how) {
    try { await post(`/api/desk/jobs/${enc(openId)}/stop`, { how }); load(); } catch (e) { toast('Could not stop', { tone: 'coral', sub: e.message }); }
  }

  let sourceQuery = '', sourceFilter = '';
  async function showPage(row, passage) {
    const dialog = h('dialog.dk-page', { 'aria-label': 'Source page' });
    const text = h('p', null, 'Loading…');
    dialog.append(h('div.dk-sec-h', null, h('b', null, row.name + ' · p. ' + passage.page),
      h('button.btn.sm', { onclick: () => dialog.close() }, 'Close')), text);
    dialog.onclose = () => dialog.remove();
    document.body.append(dialog);
    dialog.showModal();
    try {
      const page = await get(`/api/desk/jobs/${enc(openId)}/page?name=${enc(row.name)}&page=${passage.page}`);
      const at = page.text.indexOf(passage.quote);
      if (at < 0) return setText(text, 'Excerpt unavailable. Check the original document.');
      const mark = h('mark', null, passage.quote);
      replace(text, page.text.slice(0, at), mark, page.text.slice(at + passage.quote.length));
      if (dialog.open) mark.scrollIntoView({ block: 'center' });
    } catch (e) { setText(text, e.message); }
  }

  function paintSources(body) {
    const rows = detail.sources || [];
    const list = h('div.dk-sources');
    const search = h('input.input', { type: 'search', value: sourceQuery, 'aria-label': 'Search excerpts',
      placeholder: 'Search by filename, [source number] or excerpt', oninput: () => { sourceQuery = search.value; draw(); } });
    const filters = h('select.input', { 'aria-label': 'Filter excerpts', onchange: e => { sourceFilter = e.target.value; draw(); } },
      ['', 'Deadline', 'Action', 'Risk', 'Decision', 'Data quality', 'Duplicates', 'Needs attention'].map(v =>
        h('option', { value: v, selected: sourceFilter === v }, v || 'All sources')));
    function draw() {
      const cards = [];
      const q = sourceQuery.trim().toLowerCase();
      for (const r of rows) {
        const title = `[${r.id}] ${r.name}`;
        const evidence = (r.evidence || []).filter(e => !sourceFilter || ['Duplicates', 'Needs attention'].includes(sourceFilter) || e.tags.includes(sourceFilter));
        if (sourceFilter === 'Duplicates' && !r.duplicate) continue;
        if (sourceFilter === 'Needs attention' && !(r.error || r.blank || r.warning)) continue;
        if (!evidence.length && !['', 'Needs attention'].includes(sourceFilter)) continue;
        if (/^\[\d+\]$/.test(q) ? q !== '[' + r.id + ']' :
            !title.toLowerCase().includes(q) && !evidence.some(e => e.quote.toLowerCase().includes(q))) continue;
        cards.push(h('details.card.dk-source', { open: Boolean(q) },
          h('summary', null, title, r.warning ? h('span.dk-hint', null, r.warning) : null, h('span.dk-hint', null, r.error || (r.duplicate ? `Same text as [${r.duplicate}]` :
            `${r.pages} ${r.audits ? "sheets" : "pages"}${r.blank ? ' · ' + r.blank + ' without text' : ''}`))),
          detail.job.status === 'finished' ? h('button.btn.sm', { onclick: () => guideFor(r.id) }, 'Review this source') : null,
          evidence.map(e => h('blockquote', null, h('b', null, [e.sheet || `p. ${e.page}`, ...e.tags].join(' · ')), e.quote,
            e.table ? h('div.dk-hint', null, 'Table ' + e.table + ' · ' +
              Object.entries(r.audits[e.page - 1].missing).map(([k, n]) => k + ' missing ' + n).join(', ')) :
              h('button.btn.sm', { onclick: () => showPage(r, e) }, 'View page')))));
      }
      replace(list, h('p.dk-hint', { role: 'status' }, `${cards.length} matching sources`), cards);
    }
    body.append(h('div.dk-tools', null, search, filters, h('button.btn.sm', { onclick: () => {
      search.value = sourceQuery = filters.value = sourceFilter = ''; draw(); search.focus();
    } }, 'Reset')), list);
    draw();
  }

  function paintReport(body) {
    const j = detail.job;
    if (!detail.report) {
      body.append(h('div.card.dk-report', null, h('div.dk-empty', null, j.mode === 'review' ? 'View Sources for processed documents.' : j.understanding ? 'The first report comes after the first wave of tasks.' : 'Reading the files and planning the first tasks…'),
        j.understanding ? h('p.dk-und', null, h('b', null, 'What the lead understood: '), j.understanding) : null));
      return;
    }
    const md = h('div.md.dk-md');
    if (j.mode === 'review') {
      let section = null, skip = false;
      md.classList.add('dk-brief');
      for (const line of detail.report.split('\n')) {
        if (line === '## Source index') break;
        if (line.startsWith('## ')) {
          const title = line.slice(3);
          skip = title === 'Spreadsheet checks';
          if (skip) continue;
          const expanded = title === 'Agent observations' || title === 'Review highlights' || !section;
          section = h('details.dk-section', { open: expanded }, h('summary', null, title));
          md.append(section);
        } else if (line && section && !skip) {
          const parts = line.replace(/^- /, '').split(/(\[\d+\])/g);
          section.append(h('p', null, parts.map(part => /^\[\d+\]$/.test(part) ?
            h('button.btn.sm', { onclick: () => { visit('sources', part); } }, part) : part)));
        }
      }
      if (!section) md.append(h('p', null, 'No passages available. Check Sources for file details.'));
    } else renderInto(md, detail.report);
    if (j.mode === 'review' && j.status === 'finished') {
      body.append(h('div.card.dg-launch', null, h('div', null, h('b', null, 'Check the evidence'),
        h('p.dk-hint', null, 'Find exact cells and passages, ask questions and track follow-ups.')),
        h('button.btn.brand', { onclick: () => guideFor() }, 'Open review guide', icon('chev-right', 14))));
    }
    body.append(listenBar(j), h('div.card.dk-report', null, md));
  }

  // ---------- Listen: the report as a two-voice conversation. The bar (and its <audio>) lives across repaints,
  // so the 4-second poll never cuts the playback off.
  const bars = new Map();  // job id -> { el, rec, key, audio, checked }
  function listenBar(j) {
    let b = bars.get(j.id);
    if (!b) { b = { el: h('div.card.ls-bar'), rec: null, key: '', audio: null, checked: 0 }; bars.set(j.id, b); paintListen(j, b); }
    const every = b.rec && b.rec.status === 'working' ? 3000 : 30000;
    if (Date.now() - b.checked > every) { b.checked = Date.now(); refreshListen(j, b); }
    return b.el;
  }
  async function refreshListen(j, b) {
    let all = [];
    try { all = await listens(); } catch { /* voice routes absent */ }
    const rec = all.find((r) => r.source === 'desk' && r.ref === j.id) || null;
    const key = rec ? `${rec.id}:${rec.status}:${rec.done_lines}:${rec.step}` : 'none';
    if (key === b.key) return;
    b.key = key; b.rec = rec;
    paintListen(j, b);
  }
  function paintListen(j, b) {
    const rec = b.rec;
    const go = h('button.btn.sm', { onclick: async () => {
      const st = await voiceStatus(true);
      if (!voiceReady(st)) { openVoiceSettings(); return; }
      go.disabled = true;
      try { b.rec = await startListen({ source: 'desk', id: j.id, minutes: 3 }); b.key = ''; b.checked = Date.now(); paintListen(j, b); }
      catch (e) { go.disabled = false; toast('Could not start', { tone: 'coral', sub: e.message }); }
    } }, icon('headphones', 13), rec && rec.status === 'done' ? 'Make a new one' : 'Listen');
    if (rec && rec.status === 'done') {
      if (!b.audio || b.audio.dataset.id !== rec.id) b.audio = h('audio', { controls: true, preload: 'metadata', src: listenUrl(rec.id), dataset: { id: rec.id } });
      replace(b.el, icon('headphones', 16), h('span.ls-t', null, h('b', null, 'Listen. '), `Asha and Dev talk the report through · ${fmtDur(rec.seconds)}`), b.audio, go);
    } else if (rec && rec.status === 'working') {
      replace(b.el, icon('headphones', 16), h('span.ls-t', null, h('b', null, 'Making the audio… '), rec.lines ? `voicing line ${rec.done_lines} of ${rec.lines}` : (rec.step || 'writing the script')));
    } else {
      replace(b.el, icon('headphones', 16), h('span.ls-t', null, h('b', null, 'Listen to this report. '), 'Two voices talk it through in about 3 minutes.'),
        rec && rec.status === 'failed' ? h('span.ls-t.dk-cloud-err', null, rec.error) : null, h('span.spacer'), go);
    }
  }

  function paintFindings(body) {
    const fs = (detail.findings || []).slice().reverse();
    const counts = { all: fs.length, verified: fs.filter((f) => (f.check || {}).verdict === 'verified').length };
    counts.look = fs.length - counts.verified;
    const fseg = h('div.seg.dk-fseg', null, [['all', `All ${counts.all}`], ['verified', `Verified ${counts.verified}`], ['look', `Needs a look ${counts.look}`]]
      .map(([k, l]) => h('button', { 'aria-pressed': String(k === filter), onclick: () => { filter = k; paintJob(); } }, l)));
    const shown = fs.filter((f) => filter === 'all' || (filter === 'verified') === ((f.check || {}).verdict === 'verified'));
    body.append(fseg, shown.length ? h('div.dk-fs', null, shown.map(findingCard)) : h('div.dk-empty', null, 'No findings here yet.'));
  }

  function findingCard(f) {
    const c = f.check || {};
    const [vl, vt] = VERDICT[c.verdict] || ['Checking', ''];
    const sqlEv = (f.evidence || []).filter((e) => e.kind === 'sql');
    const other = (f.evidence || []).filter((e) => e.kind !== 'sql');
    const task = (detail.tasks || []).find((t) => t.id === f.task);
    const who = f.by === 'hub' ? 'the hub' : f.by === 'mock' ? 'demo worker' : task ? task.id : '';
    const ev = h('details.dk-ev', null, h('summary', null, sqlEv.length ? 'Proof: the query and its result' : 'Proof'),
      sqlEv.map((e) => h('div.dk-ev-q', null, h('pre.dk-sql', null, e.query), resultTable(e.result || {}, 'dk-res'))),
      other.map((e) => e.kind === 'file'
        ? h('div.dk-ev-f', null, icon('file', 13), h('a', { href: `/api/desk/jobs/${enc(openId)}/file?path=${enc(e.rel || '')}&${tokenQ()}` }, e.rel || e.path), ` · ${fmtBytes(e.bytes || 0)}`)
        : h('div.dk-ev-f', null, icon('file', 13), `${e.file} p.${e.page}`, e.quote ? h('q', null, e.quote) : null)),
      c.notes && c.notes.length ? h('ul.dk-notes', null, c.notes.map((n) => h('li', null, n))) : null);
    return h('article.card.dk-f', { class: `v-${c.verdict || 'checking'}` },
      h('div.dk-f-top', null,
        h('span.dk-v', { class: vt }, c.verdict === 'verified' ? icon('check', 11, 2.2) : null, vl, c.score != null ? h('em', null, ` ${Math.round(c.score * 100)}%`) : null),
        h('span.dk-k', null, f.kind), f.impact === 'high' ? h('span.dk-k.hi', null, 'high impact') : null,
        h('span.spacer'), h('span.dk-f-who', null, who), h('code.dk-f-id', null, f.id)),
      h('h3.dk-f-h', null, f.headline),
      h('p.dk-f-c', null, f.claim),
      ev);
  }

  function paintTasks(body) {
    const order = { doing: 0, todo: 1, done: 2, failed: 3, skipped: 4 };
    const ts = (detail.tasks || []).slice().sort((a, b) => (order[a.status] - order[b.status]) || (a.priority - b.priority));
    body.append(h('div.dk-tasks', null, ts.map((t) => {
      const score = t.score != null ? Math.round(t.score * 100) : null;
      return h('div.card.dk-t', { class: t.status },
        h('span.dk-t-st', { class: t.status }, t.status === 'doing' ? h('i') : null, t.status),
        h('div.dk-t-b', null,
          h('div.dk-t-n', null, h('code', null, t.id), ' ', t.title),
          h('div.dk-t-m', null, [t.kind, t.origin === 'note' ? 'your note' : null, t.tries > 1 ? `try ${t.tries}` : null,
            t.findings && t.findings.length ? `${t.findings.length} finding${t.findings.length > 1 ? 's' : ''}` : null].filter(Boolean).join(' · ')),
          t.status === 'done' && t.result ? h('details.dk-t-r', null, h('summary', null, 'What the agent said'), h('p', null, truncate(t.result, 1400))) : null),
        score != null ? h('div.dk-score', { title: 'Task reward: how much of its proof held up' }, h('i', { style: { width: `${score}%` } }), h('span', null, `${score}%`)) : null,
        t.mission_id ? h('button.btn.ghost.sm', { title: 'Watch this agent', onclick: () => nav.watchMission(t.mission_id) }, 'Watch') : null);
    })));
  }

  function paintFiles(body) {
    const fs = detail.artifacts || [];
    if (!fs.length) { body.append(h('div.dk-empty', null, 'The agents have not built a file yet. Files they save under out/ appear here.')); return; }
    body.append(h('div.card.dk-arts', null, fs.map((a) => h('a.dk-art', { href: `/api/desk/jobs/${enc(openId)}/file?path=${enc(a.path)}&${tokenQ()}` },
      icon('file', 15), h('span.dk-art-n', null, a.path.replace(/^out\//, '')), h('span.dk-art-m', null, `${fmtBytes(a.bytes)} · ${fmtAgo(a.mtime)}`), icon('down', 14)))));
  }

  function resultTable(r, cls) {
    if (r.error) return h('div.dk-cloud-err', null, r.error);
    const cols = r.columns || [];
    if (!cols.length) return h('div.dk-empty', null, 'no rows');
    const cell = (v) => (v == null ? '' : typeof v === 'number' ? (Number.isInteger(v) ? fmtNum(v) : v.toLocaleString(undefined, { maximumFractionDigits: 4 })) : truncate(String(v), 60));
    return h('div', { class: 'dk-tw ' + cls }, h('table', null,
      h('thead', null, h('tr', null, cols.map((c) => h('th', null, c)))),
      h('tbody', null, (r.rows || []).map((row) => h('tr', null, row.map((v) => h('td', { class: typeof v === 'number' ? 'n' : '' }, cell(v))))))),
      r.total > (r.rows || []).length ? h('div.dk-tw-more', null, `${fmtNum(r.total)} rows in all`) : null);
  }

  // ---------- data
  function openJob(id) {
    guidePreset = {};
    sheetQuery = sourceQuery = sourceFilter = '';
    sheetSort = 'repeats'; descending = true; scroll.scrollTop = 0;
    openId = id; detail = null; pane = 'report'; filter = 'all'; lastJobSig = ''; draftNote = '';
    if (id && location.hash.endsWith('/' + id + '/guide')) pane = 'guide';
    const want = id ? `#/desk/${id}${pane === 'guide' ? '/guide' : ''}` : '#/desk';
    if (location.hash !== want) history.pushState(null, '', want);  // Back returns to where the owner was
    paintRight();
    if (data) paintDrive();  // the library marks the open job
    load();
  }

  async function load() {
    clearTimeout(timer);
    try {
      if (!openId || !data || detail?.job.mode !== 'review') data = await get('/api/desk');
      if (openId && !(detail?.job.id === openId && detail.job.mode === 'review' && detail.job.status === 'finished')) {
        const id = openId;
        const result = await get(`/api/desk/jobs/${enc(id)}`);
        if (id === openId) detail = result;
      }
      if (!openId || detail?.job.mode !== 'review') paintDrive();
      paintRight();
    } catch (e) {
      if (e.status === 404 && openId) { openId = null; paintRight(); }
    }
    const settled = openId && detail?.job.mode === 'review' && detail.job.status === 'finished';
    if (active && (!settled || jobEl.querySelector('.dk-tools:focus-within'))) {
      timer = setTimeout(load, document.hidden ? 15000 : 4000);
    }
  }
  const refresh = () => load();

  scroll.append(head, h('div.dk-grid', null, driveCard, right));
  return {
    el,
    // The Desk tab pressed while on Desk: back to the Desk home, at the top.
    toTop() { if (openId) openJob(null); scroll.scrollTop = 0; },
    setActive(on) {
      active = on;
      if (on) {
        const m = location.hash.match(/^#\/desk\/(dj_[A-Za-z0-9]+)/);
        if ((m?.[1] || null) !== openId || (m && location.hash.endsWith('/guide') !== (pane === 'guide'))) {
          openJob(m?.[1] || null); return;
        }
        load();
      } else clearTimeout(timer);
    },
  };
}
