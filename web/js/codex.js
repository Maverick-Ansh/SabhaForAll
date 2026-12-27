// Code Codex: give it a GitHub repo, a file (PDF, notebook, source) or pasted code.
// Agent 1 (Vyakhya) explains lines: a ▸ beside every line of the files set to "Lines".
// Agent 2 (Rachana) maps everything picked: blocks, the systems they form, and how they connect.
// From GitHub you choose, file by file, Off, Overview (mapped) or Lines (mapped and explained line by line).

import { h, icon, clear, replace } from './dom.js';
import { get, post, patch, del, enc, getToken } from './api.js';
import { renderInto } from './md.js';
import { subscribe } from './store.js';
import { toast } from './notify.js';
import { createConstellation } from './constellation.js';
import { createCodexDoubtWindow } from './codex_ask.js';

// Fast, zero-dependency GitHub-palette syntax highlighter (DOM nodes only, never touches innerHTML)
const KW_PY = new Set(['def', 'class', 'return', 'import', 'from', 'as', 'if', 'elif', 'else', 'for', 'while', 'in', 'not', 'and', 'or', 'is', 'with', 'try', 'except', 'finally', 'raise', 'pass', 'break', 'continue', 'yield', 'lambda', 'async', 'await', 'assert', 'del', 'global', 'nonlocal', 'match', 'case']);
const BI_PY = new Set(['True', 'False', 'None', 'self', 'cls', 'len', 'range', 'print', 'dict', 'list', 'set', 'tuple', 'int', 'float', 'str', 'bool', 'bytes', 'object', 'type', 'isinstance', 'enumerate', 'zip', 'map', 'filter', 'sum', 'min', 'max', 'sorted', 'any', 'all', 'open', 'super', 'Exception', 'ValueError', 'TypeError', 'KeyError', 'RuntimeError', 'Path', 'torch', 'nn', 'np', 'pd']);
const KW_JS = new Set(['function', 'const', 'let', 'var', 'return', 'import', 'export', 'from', 'default', 'if', 'else', 'for', 'while', 'do', 'switch', 'case', 'break', 'continue', 'try', 'catch', 'finally', 'throw', 'new', 'class', 'extends', 'async', 'await', 'typeof', 'instanceof', 'in', 'of', 'void', 'delete', 'yield', 'interface', 'type', 'enum', 'public', 'private', 'readonly']);
const BI_JS = new Set(['true', 'false', 'null', 'undefined', 'this', 'super', 'console', 'window', 'document', 'Math', 'JSON', 'Object', 'Array', 'Map', 'Set', 'Promise', 'String', 'Number', 'Boolean', 'Error', 'Date', 'RegExp', 'fetch', 'URL']);
const KW_C = new Set(['int', 'float', 'double', 'char', 'void', 'bool', 'long', 'short', 'unsigned', 'signed', 'const', 'static', 'struct', 'class', 'enum', 'union', 'typedef', 'return', 'if', 'else', 'for', 'while', 'do', 'switch', 'case', 'break', 'continue', 'sizeof', 'namespace', 'using', 'template', 'typename', 'auto', 'public', 'private', 'protected', 'virtual', 'override', 'nullptr', 'true', 'false', 'fn', 'let', 'mut', 'pub', 'impl', 'trait', 'match', 'use', 'mod', 'crate', 'func', 'package', 'defer', 'go', 'chan', 'select', 'range', '__global__', '__device__', '__shared__']);

const SYN_RE = /(#.*$|\/\/.*$|\/\*.*?\*\/|"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|@[A-Za-z_][\w.]*|\b0[xXbBoO][\da-fA-F_]+\b|\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b|\b[A-Za-z_$][\w$]*\b)/gm;

function syntaxNodes(text, lang) {
  if (!text) return [document.createTextNode(' ')];
  const l = String(lang || '').toLowerCase();
  if (l === 'text' || l === 'markdown' || text.length > 1600) return [document.createTextNode(text)];
  const isPy = l === 'python' || l === 'bash' || l === 'yaml' || l === 'toml' || l === 'ruby' || l === 'r';
  const isJs = l === 'javascript' || l === 'typescript' || l === 'jsx' || l === 'tsx' || l === 'json';
  const kws = isPy ? KW_PY : isJs ? KW_JS : KW_C;
  const bis = isPy ? BI_PY : isJs ? BI_JS : null;
  const out = [];
  let last = 0;
  let prevKw = '';
  SYN_RE.lastIndex = 0;
  let m;
  while ((m = SYN_RE.exec(text))) {
    const tok = m[0];
    if (m.index > last) out.push(document.createTextNode(text.slice(last, m.index)));
    const c0 = tok[0];
    let cls = '';
    if ((c0 === '#' && isPy) || tok.startsWith('//') || tok.startsWith('/*')) {
      cls = 'tok-cm';
    } else if (c0 === '"' || c0 === "'" || c0 === '`') {
      cls = 'tok-str';
    } else if (c0 === '@') {
      cls = 'tok-dec';
    } else if (c0 >= '0' && c0 <= '9') {
      cls = 'tok-num';
    } else if (kws.has(tok)) {
      cls = 'tok-kw';
      prevKw = (tok === 'def' || tok === 'class' || tok === 'function' || tok === 'fn' || tok === 'func' || tok === 'struct') ? tok : '';
    } else if (prevKw) {
      cls = 'tok-fn';
      prevKw = '';
    } else if (bis && bis.has(tok)) {
      cls = 'tok-bi';
    } else {
      prevKw = '';
    }
    if (cls) out.push(h('span', { class: cls }, tok));
    else out.push(document.createTextNode(tok));
    last = m.index + tok.length;
  }
  if (last < text.length) out.push(document.createTextNode(text.slice(last)));
  return out.length ? out : [document.createTextNode(text)];
}

async function copyText(txt, label = 'Copied') {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(txt);
    } else {
      const ta = h('textarea', { style: { position: 'fixed', left: '-9999px' } });
      ta.value = txt; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
    }
    toast(label);
  } catch { toast('Could not copy', { tone: 'coral' }); }
}

const ghSvg = (paths, size = 14) => h('svg', {
  viewBox: '0 0 16 16', width: size, height: size, fill: 'currentColor', 'aria-hidden': 'true',
}, paths.map((d) => h('path', { d })));
const ICON_FOLDER = () => ghSvg(['M1.75 1A1.75 1.75 0 0 0 0 2.75v10.5C0 14.216.784 15 1.75 15h12.5A1.75 1.75 0 0 0 16 13.25v-8.5A1.75 1.75 0 0 0 14.25 3H7.5a.25.25 0 0 1-.2-.1l-.9-1.2C6.07 1.26 5.55 1 5 1H1.75Z'], 14);
const ICON_FILE = () => ghSvg(['M2 1.75C2 .784 2.784 0 3.75 0h6.586c.464 0 .909.184 1.237.513l2.914 2.914c.329.328.513.773.513 1.237v9.586A1.75 1.75 0 0 1 13.25 16h-9.5A1.75 1.75 0 0 1 2 14.25Zm1.75-.25a.25.25 0 0 0-.25.25v12.5c0 .138.112.25.25.25h9.5a.25.25 0 0 0 .25-.25V6h-2.75A1.75 1.75 0 0 1 9 4.25V1.5Zm6.75.062V4.25c0 .138.112.25.25.25h2.688l-.011-.013-2.914-2.914-.013-.011Z'], 14);
const ICON_NB = () => ghSvg(['M0 1.75A.75.75 0 0 1 .75 1h4.253c1.227 0 2.317.59 3 1.501A3.743 3.743 0 0 1 11.006 1h4.245a.75.75 0 0 1 .75.75v10.5a.75.75 0 0 1-.75.75h-4.507a2.25 2.25 0 0 0-1.591.659l-.622.621a.75.75 0 0 1-1.06 0l-.622-.621A2.25 2.25 0 0 0 5.258 13H.75a.75.75 0 0 1-.75-.75Zm7.251 10.324.004-5.073-.002-2.253A2.25 2.25 0 0 0 5.003 2.5H1.5v9h3.757a3.75 3.75 0 0 1 1.994.574ZM8.755 4.75l-.004 7.322a3.752 3.752 0 0 1 1.992-.572H14.5v-9h-3.495a2.25 2.25 0 0 0-2.25 2.25Z'], 14);
const ICON_REPO = () => ghSvg(['M2 2.5A2.5 2.5 0 0 1 4.5 0h8.75a.75.75 0 0 1 .75.75v12.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1 0-1.5h1.75v-2h-8a1 1 0 0 0-.714 1.7.75.75 0 1 1-1.072 1.05A2.495 2.495 0 0 1 2 11.5Zm10.5-1h-8a1 1 0 0 0-1 1v6.708A2.486 2.486 0 0 1 4.5 9h8ZM5 12.25a.25.25 0 0 1 .25-.25h3.5a.25.25 0 0 1 .25.25v3.25a.25.25 0 0 1-.4.2l-1.45-1.087a.249.249 0 0 0-.3 0L5.4 15.7a.25.25 0 0 1-.4-.2Z'], 15);
const ICON_BRANCH = () => ghSvg(['M9.5 3.25a2.25 2.25 0 1 1 3 2.122V6A2.5 2.5 0 0 1 10 8.5H6a1 1 0 0 0-1 1v1.128a2.251 2.251 0 1 1-1.5 0V5.372a2.25 2.25 0 1 1 1.5 0v1.836A2.493 2.493 0 0 1 6 7h4a1 1 0 0 0 1-1v-.628A2.25 2.25 0 0 1 9.5 3.25Zm-6 0a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0Zm8.25-.75a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5ZM4.25 12a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Z'], 13);

const HUE_VAR = { sky: 'var(--sky)', mint: 'var(--mint)', lilac: 'var(--lilac)', sun: 'var(--sun)', rose: 'var(--rose)', coral: 'var(--coral)' };
const hueOf = (x) => HUE_VAR[x] || 'var(--sky)';
const LANG_HUE = { python: 'sky', javascript: 'sun', typescript: 'sky', html: 'coral', css: 'lilac', scss: 'lilac', rust: 'coral', go: 'mint', c: 'lilac', cpp: 'lilac', cuda: 'mint', java: 'sun', kotlin: 'lilac', bash: 'mint', verilog: 'rose', markdown: 'rose', json: 'sun', yaml: 'rose', toml: 'rose' };
const VERB = { feeds: 'feeds', invokes: 'calls', configures: 'configures', defines: 'defines for', patches: 'patches', evaluates: 'evaluates', validates: 'validates', reuses: 'uses', contrasts: 'contrasts with' };
const LIMIT_TOTAL = 1500000, LIMIT_LINES = 100000;
const fmtN = (n) => Number(n || 0).toLocaleString('en-US');
const store = (k, v) => { try { if (v === undefined) return JSON.parse(localStorage.getItem(k) || 'null'); localStorage.setItem(k, JSON.stringify(v)); } catch { /* ignore */ } return null; };

function fmtSecs(s) {
  if (s < 50) return `about ${Math.max(10, Math.round(s / 5) * 5)} s`;
  if (s < 90) return 'about a minute';
  const m = Math.round(s / 60);
  return m < 60 ? `about ${m} min` : `about ${Math.floor(m / 60)} h ${m % 60} min`;
}

export function createCodex() {
  let active = false;
  let jobs = [];
  let models = { deep: '', reader: '', same: false, demo: false };
  let selectedId = null;
  let art = null;
  let subView = 'code'; // code | overview | relations | see | ideas
  let constellationInst = null;
  let pendingSeeFocus = null; // { cellIndex, filePath, blockId } passed directly into SeeEverything
  let search = '';
  let cleanCode = store('sabha.codex.clean') === true;
  let zenMode = false;        // zero-distraction full-screen code/notebook reading
  let intakeOpen = false;     // collapsed when an analysis is open so the UI stays sleek & GitHub-like
  let loadingJobId = null;    // non-null while fetching a Codex job so loading bar & card show immediately
  let agentsOpen = false;     // expand 2-agent telemetry drawer on demand
  let mdRawView = false;      // .md files default to rendered GitHub Preview, toggleable to raw Code
  const repoTreeOpen = new Set(); // collapsible folder tree in repo code sidebar
  let repoTreeFilter = '';
  let ideaDraft = null;   // { key, scope, file, line_start, line_end, global_line, block_id, label, text, kind }
  let editingNoteId = null;
  let previewMd = false;
  let cachedMd = '';
  let markDocClickOff = null;
  const DRAFT_STORE_KEY = 'sabha.codex.drafts';
  const loadDraftMap = () => {
    const m = store(DRAFT_STORE_KEY);
    return (m && typeof m === 'object' && !Array.isArray(m)) ? m : {};
  };
  const draftFullKey = (jobId, key) => (jobId && key ? `${jobId}:${key}` : '');
  const getSavedDraft = (jobId, key) => {
    const fk = draftFullKey(jobId, key);
    return fk ? (loadDraftMap()[fk] || null) : null;
  };
  const persistDraft = (jobId, key, text, kind) => {
    const fk = draftFullKey(jobId, key);
    if (!fk) return;
    const m = loadDraftMap();
    if (!text) {
      delete m[fk];
    } else {
      m[fk] = { text, kind: kind || 'idea', ts: Date.now() };
      const keys = Object.keys(m);
      if (keys.length > 24) {
        keys.sort((a, b) => ((m[a] && m[a].ts) || 0) - ((m[b] && m[b].ts) || 0));
        for (const oldK of keys.slice(0, keys.length - 24)) delete m[oldK];
      }
    }
    store(DRAFT_STORE_KEY, m);
  };
  const clearSavedDraft = (jobId, key) => persistDraft(jobId, key, '', 'idea');

  const doubtWin = createCodexDoubtWindow({
    onSaveAsIdea: async ({ text, anchor: a }) => {
      if (!art || !text) return;
      try {
        const note = await post(`/api/codex/${enc(art.id)}/notes`, {
          scope: (a && a.block_id) ? 'block' : (a && a.file) ? 'file' : 'codebase',
          kind: 'idea',
          file: (a && a.file) || '',
          block_id: (a && a.block_id) || '',
          text: text.slice(0, 6000),
        });
        art.notes = [...(art.notes || []), note];
        cachedMd = '';
        toast('Saved AI explanation to Ideas');
        if (!hasOpenComposer()) renderWorkspace();
      } catch (e) {
        toast('Could not save note', { sub: (e && e.message) || String(e), tone: 'coral' });
      }
    },
  });

  function openDoubtFor(anchorSpec, triggerEl) {
    if (!art) return;
    doubtWin.openFor({
      jobId: art.id,
      jobTitle: art.title || '',
      anchor: anchorSpec,
      triggerEl,
    });
  }
  let source = store('sabha.codex.source') || 'github';
  let seats = store('sabha.codex.seats') || { line_explainer: 'auto', architect: 'auto' };
  let pendingFile = null;
  let busy = false;
  let refreshTimer = 0;
  let openFile = null;      // repo code view: path of the open file
  let relFilter = 'all';    // relations view: all | code | model
  const openSys = new Set();  // overview: systems showing all their blocks
  const narrow = () => matchMedia('(max-width: 860px)').matches;
  let railOpen = !narrow() && store('sabha.codex.rail') !== false;

  // GitHub picker state
  let scan = null;
  let picks = new Map();    // path -> 'lines' | 'map'
  const openDirs = new Set(['']);
  let pickFilter = '';

  const openLoc = new Set();
  const openBlk = new Set();
  const openMb = new Set();
  const openOut = new Set();

  const el = h('section', { class: 'view cx-view' + (railOpen ? '' : ' rail-closed') });

  // ------------------------------------------------------------ header + intake

  const railCount = h('span.cx-rcnt.mono', null, '0');
  const railOpenBtn = h('button.btn.ghost.sm.cx-rail-open', {
    title: 'Show analyzed repos & files sidebar',
    onclick: () => setRail(true),
  }, icon('panel', 14), h('span', null, 'History'), railCount);
  const openIntakeBtn = h('button.btn.ghost.sm', {
    title: 'Open a new GitHub repo, notebook, PDF or pasted code',
    onclick: () => {
      intakeOpen = !intakeOpen;
      syncChrome();
      if (intakeOpen) { mainCol.scrollTo({ top: 0, behavior: 'smooth' }); ghIn.focus(); }
    },
  }, icon('plus', 13), h('span', null, 'Open repo / file'));
  const modelPill = h('span.cx-pill', null, '2 agents');
  const header = h('div.cx-top', null,
    h('div.cx-top-l', null,
      railOpenBtn,
      h('div', null,
        h('h2', null, 'Code Codex'),
        h('div.cx-sub', null, 'Browse repos, notebooks, and code like GitHub — turn explanations on whenever you want them.'))),
    h('div.cx-top-r', null, openIntakeBtn, modelPill));

  const srcBtns = {};
  const srcSeg = h('div.cx-src', null, ...[['github', 'GitHub repo'], ['file', 'File'], ['paste', 'Paste code']].map(([k, label]) => {
    srcBtns[k] = h('button', { class: 'cx-src-b', onclick: () => setSource(k) }, label);
    return srcBtns[k];
  }));

  // GitHub
  const ghIn = h('input.cx-gh-in', {
    placeholder: 'github.com/owner/repo, or a link to a folder or a file in it',
    value: store('sabha.codex.lastRepo') || '',
    onkeydown: (e) => { if (e.key === 'Enter') openRepo(); },
  });
  const ghBtn = h('button.btn.brand', { onclick: () => openRepo() }, 'Open repo');
  const ghPanel = h('div.cx-panel', null,
    h('div.cx-gh-row', null, h('span.cx-gh-ic', null, icon('layers', 16)), ghIn, ghBtn),
    h('div.cx-hint', null, 'Public repos open straight away. A private one needs a GitHub token saved in your profile.'));

  // File
  const fileLabel = h('span.cx-drop-name', null, 'Choose a PDF, a .ipynb notebook, or a source file');
  const fileInput = h('input', {
    type: 'file',
    accept: '.pdf,.ipynb,.py,.js,.ts,.tsx,.jsx,.c,.cpp,.h,.cu,.rs,.go,.java,.sh,.md,.txt,.v,.sv,.kt,.swift,.rb,.php',
    onchange: () => { pendingFile = fileInput.files && fileInput.files[0] ? fileInput.files[0] : null; paintFile(); },
  });
  const paintFile = () => {
    fileLabel.textContent = pendingFile ? `${pendingFile.name} (${(pendingFile.size / 1048576).toFixed(2)} MB)` : 'Choose a PDF, a .ipynb notebook, or a source file';
  };
  const dropZone = h('label.cx-drop', {
    ondragover: (e) => { e.preventDefault(); dropZone.classList.add('drag'); },
    ondragleave: () => dropZone.classList.remove('drag'),
    ondrop: (e) => {
      e.preventDefault();
      dropZone.classList.remove('drag');
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) { pendingFile = e.dataTransfer.files[0]; paintFile(); }
    },
  }, icon('file', 16), fileLabel, h('span.cx-drop-hint', null, 'PDF · ipynb · code'), fileInput);
  const cellStartIn = h('input.cx-num', { type: 'number', min: 0, placeholder: '0' });
  const cellEndIn = h('input.cx-num', { type: 'number', min: 0, placeholder: 'all' });
  const filePanel = h('div.cx-panel', null, dropZone,
    h('div.cx-opts', null, h('span', null, 'Only some cells (handy for a 100-page PDF):'), h('span', null, 'from'), cellStartIn, h('span', null, 'to'), cellEndIn));

  // Paste
  const pasteArea = h('textarea.cx-paste', { placeholder: 'Paste code, a script, or a notebook transcript' });
  const pastePanel = h('div.cx-panel', null, pasteArea);

  // Seats (which model each agent runs on)
  const seatSel = {};
  const seatRow = h('div.cx-seats');
  function paintSeats() {
    clear(seatRow);
    if (models.demo) { seatRow.append(h('span.cx-seat-note', null, 'Demo mode: the agents use mock models.')); return; }
    if (!models.deep && !models.reader) { seatRow.append(h('span.cx-seat-note', null, 'No model is loaded yet. Codex will wait for one.')); return; }
    if (models.same) { seatRow.append(h('span.cx-seat-note', null, `One model is loaded (${models.deep}); both agents share it.`)); return; }
    const opts = (agent) => {
      const s = h('select.cx-seat-s', { onchange: () => { seats[agent] = s.value; store('sabha.codex.seats', seats); } },
        h('option', { value: 'auto' }, 'Auto: share both'),
        h('option', { value: 'deep' }, `deep · ${models.deep}`),
        h('option', { value: 'reader' }, `reader · ${models.reader}`));
      s.value = seats[agent] || 'auto';
      seatSel[agent] = s;
      return s;
    };
    seatRow.append(
      h('label.cx-seat', null, h('span', null, 'Vyakhya (lines) on'), opts('line_explainer')),
      h('label.cx-seat', null, h('span', null, 'Rachana (map) on'), opts('architect')),
      h('span.cx-seat-note', { title: 'Auto starts each agent on its own model and lets it borrow the other one whenever that one is idle.' }, 'Auto keeps both models busy.'));
  }

  const startBtn = h('button.btn.brand', { onclick: () => handleStart() }, icon('spark', 15), 'Analyze');
  const intakeErr = h('div.cx-err', { hidden: true });
  const goRow = h('div.cx-go', null, intakeErr, startBtn);
  const picker = h('div.cx-pick', { hidden: true });

  const intakeCard = h('div.cx-intake', null, srcSeg, ghPanel, filePanel, pastePanel, seatRow, goRow);
  const jobsBar = h('div.cx-jobs.scroll');
  const railTitleCnt = h('span.cx-rcnt.mono', null, '0');
  const syncRailBtn = h('button.btn.ghost.sm.icon', {
    title: 'Sync saved analyses from Hugging Face cloud archive',
    onclick: async () => {
      syncRailBtn.disabled = true;
      try {
        const res = await post('/api/codex/sync');
        jobs = res.jobs || jobs;
        renderJobsBar();
        const cnt = (res.cloud && res.cloud.count) || 0;
        if (res.cloud && res.cloud.error) toast('HF sync warning', { sub: res.cloud.error, tone: 'coral' });
        else if (res.cloud && !res.cloud.has_token) toast('Add HF_TOKEN in Profile or Colab Secrets for cloud history');
        else toast(cnt ? `Synced ${cnt} analysis${cnt === 1 ? '' : 'es'} from HF` : 'HF archive up to date');
        if (!selectedId && jobs.length) await loadJob(jobs[0].id);
      } catch (e) {
        toast('Could not sync HF archive', { sub: String((e && e.message) || e), tone: 'coral' });
      } finally {
        syncRailBtn.disabled = false;
      }
    },
  }, icon('refresh', 13));
  const rail = h('aside.cx-rail', null,
    h('div.cx-rail-h', null,
      h('span.micro', null, 'Analyses'),
      railTitleCnt,
      syncRailBtn,
      h('button.btn.ghost.sm.icon', {
        title: 'Open a new repo or file',
        onclick: () => { intakeOpen = true; syncChrome(); mainCol.scrollTo({ top: 0, behavior: 'smooth' }); ghIn.focus(); if (narrow()) setRail(false); },
      }, icon('plus', 14)),
      h('button.btn.ghost.sm.icon', {
        title: 'Collapse sidebar',
        onclick: () => setRail(false),
      }, icon('panel', 14))),
    jobsBar);
  const workspace = h('div');
  const zenFab = h('div.zen-fab', { hidden: true });
  const mainCol = h('div.cx-main.scroll', null, header, intakeCard, picker, workspace);
  el.append(rail, mainCol, zenFab);

  function setZen(on) {
    zenMode = !!(on && art);
    document.body.classList.toggle('zen', zenMode);
    el.classList.toggle('cx-zen', zenMode);
    renderZenFab();
  }

  function renderZenFab() {
    if (!zenMode || !art) { zenFab.hidden = true; return; }
    const explainOn = !cleanCode;
    const label = isRepo() && openFile ? openFile.split('/').pop() : (art.title || '');
    zenFab.replaceChildren(
      label ? h('span.zen-fab-name', { title: openFile || art.title }, label) : null,
      h('button', {
        type: 'button',
        class: 'cx-exp-toggle' + (explainOn ? ' on' : ''),
        title: explainOn ? 'Switch to clean GitHub mode' : 'Turn Explanations ON',
        onclick: () => {
          cleanCode = !cleanCode;
          store('sabha.codex.clean', cleanCode);
          renderWorkspace();
          renderZenFab();
        },
      }, h('span.cx-exp-lbl', null, explainOn ? 'Explain' : 'GitHub'), h('span.cx-sw-track', null, h('i.cx-sw-thumb'))),
      h('button.btn.ghost.sm', { type: 'button', title: 'Exit Zen mode (Esc / Z)', onclick: () => setZen(false) }, icon('x', 13), 'Exit Zen'),
    );
    zenFab.hidden = false;
  }

  function setRail(open) {
    railOpen = open;
    el.classList.toggle('rail-closed', !open);
    if (!narrow()) store('sabha.codex.rail', open);
    if (subView === 'see' && constellationInst && constellationInst.fit) {
      setTimeout(() => constellationInst && constellationInst.fit(), 220);
    }
  }

  function syncChrome() {
    const showIntake = (!art && !loadingJobId) || intakeOpen || !!scan;
    intakeCard.hidden = !showIntake;
    header.hidden = (!!art || !!loadingJobId) && !showIntake;
    picker.hidden = source !== 'github' || !scan;
  }

  function setSource(k) {
    source = k;
    store('sabha.codex.source', k);
    for (const [key, b] of Object.entries(srcBtns)) b.classList.toggle('on', key === k);
    ghPanel.hidden = k !== 'github';
    filePanel.hidden = k !== 'file';
    pastePanel.hidden = k !== 'paste';
    goRow.hidden = k === 'github';
    syncChrome();
    setErr('');
  }

  function setErr(msg) {
    intakeErr.textContent = msg || '';
    intakeErr.hidden = !msg;
  }

  // ------------------------------------------------------------ GitHub: open + pick

  async function openRepo() {
    const url = ghIn.value.trim();
    if (!url || busy) return;
    busy = true;
    setErr('');
    ghBtn.disabled = true;
    replace(ghBtn, h('span.cx-spin'), 'Listing files…');
    try {
      const res = await post('/api/codex/repo/scan', { url });
      store('sabha.codex.lastRepo', url);
      scan = res;
      picks = new Map();
      for (const p of res.suggested || []) picks.set(p, 'map');
      for (const p of res.suggested_lines || []) picks.set(p, 'lines');
      openDirs.clear();
      openDirs.add('');
      autoOpen();
      pickFilter = '';
      renderPicker();
      picker.hidden = false;
      requestAnimationFrame(() => picker.scrollIntoView({ behavior: 'smooth', block: 'start' }));
    } catch (e) {
      const m = String((e && e.message) || e);
      ghPanel.after(intakeErr);
      setErr(m);
    } finally {
      busy = false;
      ghBtn.disabled = false;
      replace(ghBtn, 'Open repo');
    }
  }

  function autoOpen() {
    // open the folders that hold picked files, as long as the list stays short
    const dirs = new Set();
    for (const p of picks.keys()) {
      const parts = p.split('/');
      for (let i = 1; i < parts.length; i++) dirs.add(parts.slice(0, i).join('/'));
    }
    const top = new Set(scan.files.map((f) => f.path.split('/')[0]));
    if (top.size + dirs.size * 6 < 260) for (const d of dirs) openDirs.add(d);
  }

  function tree() {
    const root = { name: '', path: '', dirs: new Map(), files: [] };
    for (const f of scan.files) {
      const parts = f.path.split('/');
      let node = root;
      for (let i = 0; i < parts.length - 1; i++) {
        const p = parts.slice(0, i + 1).join('/');
        if (!node.dirs.has(parts[i])) node.dirs.set(parts[i], { name: parts[i], path: p, dirs: new Map(), files: [] });
        node = node.dirs.get(parts[i]);
      }
      node.files.push(f);
    }
    return root;
  }
  const allFiles = (node) => [...node.files, ...Array.from(node.dirs.values()).flatMap(allFiles)];
  const codeLike = (f) => f.ok && ['source', 'notebook', 'test'].includes(f.kind);

  function modeSeg(cur, onSet, disabled) {
    const b = (m, label, title) => h('button', {
      class: 'cx-mode-b' + (cur === m ? ' on ' + m : ''),
      disabled: disabled || null,
      title,
      onclick: (e) => { e.stopPropagation(); onSet(m); },
    }, label);
    return h('div.cx-mode', null,
      b('off', 'Off', 'Leave this out'),
      b('view', 'View', 'Browse like GitHub (instant, no AI wait)'),
      b('map', 'Overview', 'Rachana maps it into blocks and systems'),
      b('lines', 'Lines', 'Also explain every line'));
  }

  function setPick(path, m) {
    if (m === 'off') picks.delete(path); else picks.set(path, m);
  }

  function renderPicker() {
    const oldTree = picker.querySelector('.cx-tree');
    const keepScroll = oldTree ? oldTree.scrollTop : 0;   // a click on a mode must not throw the list back to the top
    clear(picker);
    if (!scan) return;
    const byPath = new Map(scan.files.map((f) => [f.path, f]));
    let viewF = 0, mapF = 0, mapL = 0, linF = 0, linL = 0;
    for (const [p, m] of picks) {
      const f = byPath.get(p);
      if (!f) continue;
      if (m === 'lines') { linF++; linL += f.est_lines; }
      else if (m === 'view') { viewF++; }
      else { mapF++; mapL += f.est_lines; }
    }
    const total = mapL + linL;
    const browseOnly = picks.size > 0 && mapF === 0 && linF === 0;
    const over = total > LIMIT_TOTAL ? `That is about ${fmtN(total)} lines; keep it under ${fmtN(LIMIT_TOTAL)}.`
      : linL > LIMIT_LINES ? `About ${fmtN(linL)} lines are set to Lines; keep that under ${fmtN(LIMIT_LINES)} and use Overview for the rest.` : '';
    // Parallel dual-GPU vLLM batching (~12 lines/s line-by-line, ~45 lines/s map; auto-tiered above 25k LOC up to 1.5M LOC).
    const secs = browseOnly ? 0 : 10 + Math.max(linL / 12, total > 25000 ? 45 + total / 2500 : total / 45);

    const filterIn = h('input.cx-pick-filter', {
      placeholder: 'Filter files',
      value: pickFilter,
      oninput: (e) => { pickFilter = e.target.value; paintRows(); },
    });
    const rows = h('div.cx-tree');
    const quick = (label, fn, title) => h('button.cx-chip-b', { title, onclick: () => { fn(); renderPicker(); } }, label);

    const codeFilesTotal = scan.files.filter((f) => f.ok && ['source', 'notebook', 'test', 'config'].includes(f.kind)).length;
    const readableTotal = scan.files.filter((f) => f.ok && f.kind !== 'vendor').length;
    picker.append(
      h('div.cx-pick-hd', null,
        h('div.cx-pick-t', null,
          h('strong', null, `${scan.owner}/${scan.repo}`),
          h('span.cx-pick-ref', null, `${scan.ref} · ${String(scan.sha || '').slice(0, 7)}`),
          scan.prefix ? h('span.cx-pick-ref', null, `${scan.prefix}/`) : null,
          h('span.cx-pick-meta', null, `${fmtN(scan.files.length)} files (${fmtN(codeFilesTotal)} code · ${fmtN(readableTotal)} readable)${scan.truncated ? ' (list cut short)' : ''} · listed in ${scan.seconds}s`)),
        h('div.cx-pick-acts', null,
          h('button.btn.brand.sm', {
            title: 'Open all readable files immediately in clean GitHub mode (explanations off, zero AI wait)',
            onclick: () => {
              picks = new Map();
              for (const f of scan.files) if (f.ok && f.kind !== 'vendor') picks.set(f.path, 'view');
              cleanCode = true;
              store('sabha.codex.clean', true);
              startRepo();
            },
          }, ICON_REPO(), 'Browse like GitHub'),
          quick('Suggested', () => { picks = new Map(); for (const p of scan.suggested || []) picks.set(p, 'map'); for (const p of scan.suggested_lines || []) picks.set(p, 'lines'); }, 'A sensible first pick: the main source files'),
          quick('All code', () => { for (const f of scan.files) if (f.ok && ['source', 'notebook', 'test', 'config'].includes(f.kind) && !picks.has(f.path)) picks.set(f.path, 'map'); }, 'Every source, notebook, test, and config file in this repository'),
          quick('All files', () => { for (const f of scan.files) if (f.ok && f.kind !== 'vendor' && !picks.has(f.path)) picks.set(f.path, 'map'); }, 'Every readable non-vendor file in this repository (code, tests, configs, docs)'),
          quick('Clear', () => { picks = new Map(); }, 'Pick nothing'),
          filterIn)),
      h('div.cx-pick-legend', null,
        h('span', null, h('b.view', null, 'View'), ' instant GitHub reading (explanations off).'),
        h('span', null, h('b.map', null, 'Overview'), ' Rachana maps blocks, systems & links.'),
        h('span', null, h('b.lines', null, 'Lines'), ' + Vyakhya explains every line.')),
      rows,
      h('div.cx-pick-ft', null,
        h('div.cx-pick-sum', null,
          viewF ? h('span', null, h('b.view', null, String(viewF)), ' browse') : null,
          h('span', null, h('b.map', null, String(mapF)), ` overview · ~${fmtN(mapL)} lines`),
          h('span', null, h('b.lines', null, String(linF)), ` line by line · ~${fmtN(linL)} lines`),
          browseOnly ? h('span.cx-pick-eta', null, 'Instant open (GitHub mode)') : (total ? h('span.cx-pick-eta', null, `${fmtSecs(secs)} on this box`) : null),
          over ? h('span.cx-pick-over', null, over) : null),
        h('button.btn.brand', {
          disabled: !picks.size || !!over || busy || null,
          onclick: () => startRepo(),
        }, icon(browseOnly ? 'eye' : 'spark', 15), picks.size ? (browseOnly ? `Open ${picks.size} file${picks.size > 1 ? 's' : ''}` : `Analyze ${picks.size} file${picks.size > 1 ? 's' : ''}`) : 'Pick some files')));

    function fileRow(f, depth, showPath) {
      const cur = picks.get(f.path) || 'off';
      return h('div', { class: 'cx-row file' + (cur !== 'off' ? ' picked ' + cur : '') + (f.ok ? '' : ' na'), style: { '--d': depth } },
        modeSeg(cur, (m) => { setPick(f.path, m); renderPicker(); }, !f.ok),
        h('span.cx-ldot', { style: { background: hueOf(LANG_HUE[f.lang] || 'sky') } }),
        h('span.cx-row-n', { title: f.path }, showPath ? f.path : f.path.split('/').pop()),
        f.kind !== 'source' ? h('span.cx-kind', null, f.kind) : null,
        h('span.cx-row-m', null, f.ok ? `~${fmtN(f.est_lines)} lines` : f.why));
    }

    function paintRows() {
      clear(rows);
      const q = pickFilter.trim().toLowerCase();
      if (q) {
        const hits = scan.files.filter((f) => f.path.toLowerCase().includes(q)).slice(0, 400);
        if (!hits.length) rows.append(h('div.cx-row.empty', null, 'No file matches.'));
        hits.forEach((f) => rows.append(fileRow(f, 0, true)));
        return;
      }
      const walk = (node, depth) => {
        const dirs = Array.from(node.dirs.values()).sort((a, b) => a.name.localeCompare(b.name));
        for (const d of dirs) {
          const files = allFiles(d);
          const pickedN = files.filter((f) => picks.has(f.path)).length;
          const targets = files.filter(codeLike).length ? files.filter(codeLike) : files.filter((f) => f.ok);
          const modes = new Set(targets.map((f) => picks.get(f.path) || 'off'));
          const cur = modes.size === 1 ? [...modes][0] : 'mixed';
          const isOpen = openDirs.has(d.path);
          rows.append(h('div', {
            class: 'cx-row dir' + (pickedN ? ' has' : ''), style: { '--d': depth },
            onclick: () => { if (openDirs.has(d.path)) openDirs.delete(d.path); else openDirs.add(d.path); paintRows(); },
          },
          modeSeg(cur, (m) => { for (const f of targets) setPick(f.path, m); renderPicker(); }, !targets.length),
          h('span.cx-caret', null, isOpen ? '▾' : '▸'),
          h('span.cx-row-n', null, d.name + '/'),
          h('span.cx-row-m', null, pickedN ? `${pickedN} of ${files.length} picked` : `${files.length} files`)));
          if (isOpen) walk(d, depth + 1);
        }
        for (const f of node.files.sort((a, b) => a.path.localeCompare(b.path))) rows.append(fileRow(f, depth, false));
      };
      walk(tree(), 0);
    }
    paintRows();
    rows.scrollTop = keepScroll;
  }

  async function startRepo() {
    if (busy || !scan) return;
    busy = true;
    setErr('');
    try {
      const files = Array.from(picks.entries()).map(([path, mode]) => ({ path, mode }));
      const created = await post('/api/codex', { repo: { scan_id: scan.id, files }, seats });
      selectedId = created.id;
      openFile = null;
      subView = 'code';
      scan = null;
      intakeOpen = false;
      picker.hidden = true;
      await refreshList();
      await loadJob(created.id);
      mainCol.scrollTo({ top: 0, behavior: 'smooth' });
    } catch (e) {
      picker.append(intakeErr);
      setErr(String((e && e.message) || e));
    } finally {
      busy = false;
    }
  }

  // ------------------------------------------------------------ file / paste start

  async function uploadFile(file) {
    const headers = { 'Content-Type': 'application/octet-stream' };
    const tok = getToken();
    if (tok) { headers.Authorization = `Bearer ${tok}`; headers['X-Sabha-Token'] = tok; }
    const res = await fetch(`/api/codex/upload?name=${enc(file.name)}`, { method: 'POST', headers, body: file });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `Upload failed (${res.status})`);
    return data;
  }

  async function handleStart() {
    if (busy) return;
    goRow.prepend(intakeErr);
    setErr('');
    const cs = cellStartIn.value.trim() !== '' ? Number(cellStartIn.value) : null;
    const ce = cellEndIn.value.trim() !== '' ? Number(cellEndIn.value) : null;
    try {
      busy = true;
      startBtn.disabled = true;
      let payload;
      if (source === 'file') {
        if (!pendingFile) { setErr('Choose a file first.'); return; }
        replace(startBtn, h('span.cx-spin'), 'Uploading…');
        const up = await uploadFile(pendingFile);
        payload = { upload_id: up.upload_id, title: pendingFile.name };
        if (cs != null && Number.isFinite(cs)) payload.cell_start = cs;
        if (ce != null && Number.isFinite(ce)) payload.cell_end = ce;
      } else {
        if (!pasteArea.value.trim()) { setErr('Paste some code first.'); return; }
        payload = { code: pasteArea.value, title: 'Pasted code' };
      }
      payload.seats = seats;
      replace(startBtn, h('span.cx-spin'), 'Starting the agents…');
      const created = await post('/api/codex', payload);
      pendingFile = null;
      fileInput.value = '';
      paintFile();
      pasteArea.value = '';
      selectedId = created.id;
      subView = 'code';
      intakeOpen = false;
      await refreshList();
      await loadJob(created.id);
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      busy = false;
      startBtn.disabled = false;
      replace(startBtn, icon('spark', 15), 'Analyze');
    }
  }

  // ------------------------------------------------------------ jobs

  async function refreshList() {
    try {
      const res = await get('/api/codex');
      jobs = res.jobs || [];
      models = res.models || models;
      modelPill.textContent = models.demo ? '2 agents · demo' : models.same ? `2 agents · ${models.deep}` : models.deep ? `2 agents · ${models.deep} + ${models.reader}` : '2 agents · waiting for a model';
      paintSeats();
      renderJobsBar();
      if (!selectedId && jobs.length) {
        const last = store('sabha.codex.job');   // a reload comes back to the job you had open
        selectedId = jobs.some((j) => j.id === last) ? last : jobs[0].id;
        await loadJob(selectedId);
      } else if (!jobs.length) {
        art = null;
        renderWorkspace();
      }
    } catch { /* offline or not signed in */ }
  }

  const loadingFilePaths = new Set();
  const jobCache = new Map();

  const loadBar = h('div.cx-loadbar', { hidden: true }, h('div.cx-loadbar-fill'));
  mainCol.prepend(loadBar);

  function setLoadingBar(on) {
    loadBar.hidden = !on;
  }

  async function ensureFileCells(path) {
    if (!art || !path) return;
    const allCells = (art.doc && art.doc.cells) || [];
    const need = allCells.some((c) => fileOfCell(c) === path && c._lazy);
    if (!need || loadingFilePaths.has(path)) return;
    loadingFilePaths.add(path);
    setLoadingBar(true);
    const jobId = art.id;
    try {
      const res = await get(`/api/codex/${enc(jobId)}/cells?path=${enc(path)}`);
      if (!art || art.id !== jobId) return;
      const byIdx = new Map((res.cells || []).map((c) => [Number(c.index), c]));
      art.doc.cells = (art.doc.cells || []).map((c) => byIdx.get(Number(c.index)) || c);
      if (res.line_explanations && typeof res.line_explanations === 'object') {
        art.line_explanations = { ...(art.line_explanations || {}), ...res.line_explanations };
      }
      jobCache.set(jobId, art);
      renderWorkspace();
    } catch (err) {
      toast('Could not load file', { sub: err.message, tone: 'coral' });
    } finally {
      loadingFilePaths.delete(path);
      if (!loadingFilePaths.size && !loadingJobId) setLoadingBar(false);
    }
  }

  async function loadJob(id, { force = false } = {}) {
    if (!id) return;
    const switching = !art || art.id !== id;
    const meta = jobs.find((j) => j.id === id);
    selectedId = id;
    store('sabha.codex.job', id);
    renderJobsBar();
    if (switching) {
      loadingJobId = id;
      intakeOpen = false;
      syncChrome();
      setLoadingBar(true);
      if (jobCache.has(id)) {
        // 0ms instant switch from memory cache while fresh state syncs silently!
        art = jobCache.get(id);
        openFile = null;
        renderWorkspace();
      } else {
        art = null;
        clear(workspace);
        const label = (meta && meta.title) ? meta.title : 'codebase';
        const isCloudOnly = meta && meta.in_cloud && !meta.on_box;
        workspace.appendChild(h('div.cx-loading-card', null,
          h('div.cx-loading-track', null, h('div.cx-loading-bar')),
          h('div.cx-empty-t', null, `Opening ${label}…`),
          h('div.dim', null, isCloudOnly ? 'Pulling saved Codex from Hugging Face archive…' : 'Loading file tree & map…')));
      }
    }
    try {
      const qFile = (!switching && openFile) ? `&file=${enc(openFile)}` : '';
      const next = await get(`/api/codex/${enc(id)}?slim=1${qFile}`);
      if (selectedId !== id) return;
      loadingJobId = null;
      setLoadingBar(false);
      const firstLoad = !art || art.id !== next.id || switching;
      if (!firstLoad && !force && hasOpenComposer()) {
        // Never tear down the workspace DOM while the user is writing an idea/note!
        deferredRefresh = true;
        if (next.agents) art.agents = next.agents;
        if (next.status) art.status = next.status;
        paintAgents();
        return;
      }
      // Preserve any already-hydrated lazy cells across refreshes/re-visits
      const prevArt = jobCache.get(id) || (art && art.id === id ? art : null);
      if (prevArt && prevArt.doc && Array.isArray(prevArt.doc.cells) && next.doc && Array.isArray(next.doc.cells)) {
        const prevLoaded = new Map(prevArt.doc.cells.filter((c) => c && !c._lazy).map((c) => [Number(c.index), c]));
        next.doc.cells = next.doc.cells.map((c) => (c && c._lazy && prevLoaded.has(Number(c.index))) ? prevLoaded.get(Number(c.index)) : c);
        if (prevArt.line_explanations) next.line_explanations = { ...prevArt.line_explanations, ...(next.line_explanations || {}) };
      }
      art = next;
      jobCache.set(id, art);
      if (firstLoad) {
        openLoc.clear(); openBlk.clear(); openMb.clear(); openOut.clear();
        repoTreeOpen.clear();
        repoTreeFilter = '';
        openFile = null;
        mdRawView = false;
        intakeOpen = false;
        agentsOpen = false;
        ideaDraft = null;
        for (const m of (art.multiblocks || [])) openMb.add(m.id);
        for (const c of ((art.doc && art.doc.cells) || [])) {
          if (c && (c.output || (c.rich_outputs && c.rich_outputs.length))) openOut.add(c.index);
        }
      } else if (!openMb.size) {
        for (const m of (art.multiblocks || [])) openMb.add(m.id);
      }
      if (subView === 'see' && !firstLoad && constellationInst) {
        constellationInst.update(art);
        paintAgents();
        return;
      }
      renderWorkspace();
    } catch (err) {
      if (selectedId !== id) return;
      loadingJobId = null;
      setLoadingBar(false);
      if (!art || art.id !== id) {
        clear(workspace);
        workspace.appendChild(h('div.cx-empty', null,
          h('div.cx-empty-t', null, 'Could not open this codebase'),
          h('div.dim', null, (err && err.message) || 'Network error'),
          h('button.btn.brand.sm', { style: { marginTop: '12px' }, onclick: () => loadJob(id, { force: true }) }, 'Try again')));
      }
    }
  }

  function isTypingInWorkspace() {
    const ae = document.activeElement;
    if (!ae || !workspace.contains(ae)) return false;
    return /^(TEXTAREA|INPUT)$/.test(ae.tagName) && !ae.classList.contains('cx-search');
  }

  function hasOpenComposer() {
    if (ideaDraft || editingNoteId) return true;
    if (isTypingInWorkspace()) return true;
    return !!workspace.querySelector('.cx-idea-form.cx-inline-live');
  }

  let deferredRefresh = false;
  function flushDeferredRefresh() {
    if (!deferredRefresh || hasOpenComposer()) return;
    deferredRefresh = false;
    scheduleRefresh();
  }
  function scheduleRefresh() {
    if (refreshTimer) return;
    refreshTimer = setTimeout(async () => {
      refreshTimer = 0;
      if (!active) return;
      if (hasOpenComposer()) { deferredRefresh = true; return; }
      await refreshList();
      if (hasOpenComposer()) { deferredRefresh = true; return; }
      if (selectedId) await loadJob(selectedId);
    }, 900);
  }

  async function deleteJob(id, title) {
    try {
      await del(`/api/codex/${enc(id)}`);
      if (selectedId === id) {
        selectedId = null;
        art = null;
        ideaDraft = null;
        if (store('sabha.codex.job') === id) store('sabha.codex.job', '');
      }
      jobs = jobs.filter((x) => x.id !== id);
      toast(`Deleted ${title || 'analysis'}`);
      await refreshList();
    } catch (e) {
      toast('Could not delete', { sub: String((e && e.message) || e), tone: 'coral' });
    }
  }

  function renderJobsBar() {
    clear(jobsBar);
    railCount.textContent = String(jobs.length);
    railTitleCnt.textContent = String(jobs.length);
    if (!jobs.length) {
      jobsBar.appendChild(h('div.cx-rail-empty', null, 'No analyses yet. Paste a GitHub repo or drop a file.'));
      return;
    }
    for (const j of jobs) {
      const done = j.counts ? j.counts.lines_done : 0, tot = j.counts ? j.counts.lines_total : 0;
      const nNotes = (j.counts && j.counts.notes) || 0;
      const nSeen = (j.counts && j.counts.seen_blocks) || 0;
      const nBlk = (j.counts && j.counts.blocks) || 0;
      const lm = j.latest_mark;
      const markShort = lm && (lm.page ? `p.${lm.page}` : (lm.label || '').slice(0, 16));
      const meta = (j.source_type === 'repo'
        ? `${j.files || 0} files${tot ? ` · ${done}/${tot} LOC` : ''}`
        : `${done}/${tot} LOC`)
        + (nSeen ? ` · ✓ ${nSeen}${nBlk ? '/' + nBlk : ''}` : '')
        + (markShort ? ` · 🔖 ${markShort}` : '')
        + (nNotes ? ` · ${nNotes} idea${nNotes > 1 ? 's' : ''}` : '')
        + (j.in_cloud && !j.on_box ? ' · HF' : '');
      let armed = false;
      let armTimer = 0;
      const startRename = (e) => {
        e.stopPropagation();
        if (row.classList.contains('renaming')) return;
        row.classList.add('renaming');
        const oldTitle = j.title || '';
        const inEl = h('input.cx-jrename-in', {
          type: 'text',
          value: oldTitle,
          maxlength: '140',
          'aria-label': 'Rename analysis',
        });
        let doneRename = false;
        const finish = async (save) => {
          if (doneRename) return;
          doneRename = true;
          const nextTitle = inEl.value.trim();
          row.classList.remove('renaming');
          if (!save || !nextTitle || nextTitle === oldTitle) {
            renderJobsBar();
            return;
          }
          try {
            const upd = await patch(`/api/codex/${enc(j.id)}`, { title: nextTitle });
            j.title = (upd && upd.title) || nextTitle;
            if (art && art.id === j.id) {
              art.title = j.title;
              if (art.doc) art.doc.title = j.title;
              const h3 = workspace.querySelector('.cx-head h3');
              if (h3) h3.textContent = j.title;
            }
            toast(`Renamed to "${j.title}"`);
            renderJobsBar();
          } catch (err) {
            toast('Could not rename', { sub: String((err && err.message) || err), tone: 'coral' });
            renderJobsBar();
          }
        };
        inEl.addEventListener('keydown', (ke) => {
          ke.stopPropagation();
          if (ke.key === 'Enter') { ke.preventDefault(); finish(true); }
          else if (ke.key === 'Escape') { ke.preventDefault(); finish(false); }
        });
        inEl.addEventListener('blur', () => finish(true));
        inEl.addEventListener('click', (ce) => ce.stopPropagation());
        clear(row);
        row.appendChild(inEl);
        requestAnimationFrame(() => { inEl.focus(); inEl.select(); });
      };
      const dotRenameBtn = h('span', {
        class: 'cx-dot-edit',
        role: 'button',
        tabindex: '0',
        title: `Rename "${j.title}"`,
        'aria-label': `Rename ${j.title}`,
        onclick: startRename,
        onkeydown: (ke) => { if (ke.key === 'Enter' || ke.key === ' ') { ke.preventDefault(); startRename(ke); } },
      },
        h('span', { class: 'cx-dot ' + (j.status || '') }),
        h('span.cx-dot-pen', null, icon('pen', 11)));
      const delBtn = h('button.cx-jdel', {
        title: `Delete "${j.title}"`,
        onclick: async (e) => {
          e.stopPropagation();
          if (!armed) {
            armed = true;
            delBtn.classList.add('armed');
            delBtn.textContent = 'delete?';
            armTimer = setTimeout(() => { armed = false; delBtn.classList.remove('armed'); clear(delBtn); delBtn.appendChild(icon('x', 12)); }, 2800);
            return;
          }
          clearTimeout(armTimer);
          delBtn.disabled = true;
          await deleteJob(j.id, j.title);
        },
      }, icon('x', 12));
      const row = h('div', { class: 'cx-job-row' + (j.id === selectedId ? ' active' : '') },
        h('button', {
          class: 'cx-job-chip' + (j.id === selectedId ? ' active' : ''),
          'data-id': j.id,
          title: `${j.title}${j.note ? ' — ' + j.note : ''}`,
          onclick: () => { loadJob(j.id); if (narrow()) setRail(false); },
          ondblclick: startRename,
        },
        dotRenameBtn,
        h('div.cx-jbody', null,
          h('div.cx-jname', null, j.title),
          h('div.cx-jmeta.mono', null, j.source_type === 'repo' ? 'repo · ' + meta : meta))),
        delBtn);
      jobsBar.appendChild(row);
    }
  }

  function hideSee() {
    if (constellationInst) { constellationInst.destroy(); constellationInst = null; }
  }

  const isRepo = () => art && art.doc && art.doc.source_type === 'repo';
  const cellOf = (idx) => ((art && art.doc && art.doc.cells) || []).find((c) => c.index === idx);
  const fileOfCell = (c) => (c && (c.path || c.label)) || '';

  function seenSets() {
    const s = (art && art.seen) || {};
    return {
      blocks: new Set((s.blocks || []).map(String)),
      cells: new Set((s.cells || []).map(Number)),
      files: new Set((s.files || []).map(String)),
    };
  }

  function applyLocalSeen(spec = {}) {
    if (!art) return;
    const { blocks: bset, cells: cset, files: fset } = seenSets();
    const docCells = (art.doc && art.doc.cells) || [];
    const allBlocks = art.blocks || [];
    const mbs = art.multiblocks || [];
    const blocksByCell = new Map();
    const blockToCell = new Map();
    for (const b of allBlocks) {
      if (b.cell_index != null && b.id) {
        const ci = Number(b.cell_index);
        if (!blocksByCell.has(ci)) blocksByCell.set(ci, []);
        blocksByCell.get(ci).push(b.id);
        blockToCell.set(b.id, ci);
      }
    }
    const cellsByFile = new Map();
    const cellToFile = new Map();
    for (const c of docCells) {
      const ci = Number(c.index);
      const fp = fileOfCell(c).split(' · ')[0];
      if (fp) {
        if (!cellsByFile.has(fp)) cellsByFile.set(fp, []);
        cellsByFile.get(fp).push(ci);
        cellToFile.set(ci, fp);
      }
    }
    const doneVal = spec.done === undefined || spec.done === null ? null : !!spec.done;
    const touchedCells = new Set();
    const touchedFiles = new Set();

    if (spec.multiblock_id || spec.system_id) {
      const mid = String(spec.multiblock_id || spec.system_id);
      const mb = mbs.find((m) => String(m.id) === mid);
      const bids = mb ? (mb.block_ids || []).map(String) : [];
      if (bids.length) {
        const want = doneVal === null ? !bids.every((id) => bset.has(id)) : doneVal;
        for (const bid of bids) {
          if (want) bset.add(bid); else bset.delete(bid);
          if (blockToCell.has(bid)) touchedCells.add(blockToCell.get(bid));
        }
      }
    }
    if (spec.file) {
      const fp = String(spec.file).split(' · ')[0];
      const fCells = cellsByFile.get(fp) || [];
      const fBids = fCells.flatMap((ci) => blocksByCell.get(ci) || []);
      const cur = fset.has(fp) || (fBids.length ? fBids.every((id) => bset.has(id)) : (fCells.length > 0 && fCells.every((ci) => cset.has(ci))));
      const want = doneVal === null ? !cur : doneVal;
      if (want) fset.add(fp); else fset.delete(fp);
      for (const ci of fCells) { if (want) cset.add(ci); else cset.delete(ci); }
      for (const bid of fBids) { if (want) bset.add(bid); else bset.delete(bid); }
    }
    if (spec.cell_index != null) {
      const ci = Number(spec.cell_index);
      const cBids = blocksByCell.get(ci) || [];
      const cur = cset.has(ci) || (cBids.length > 0 && cBids.every((id) => bset.has(id)));
      const want = doneVal === null ? !cur : doneVal;
      if (want) cset.add(ci); else cset.delete(ci);
      for (const bid of cBids) { if (want) bset.add(bid); else bset.delete(bid); }
      if (cellToFile.has(ci)) touchedFiles.add(cellToFile.get(ci));
    }
    if (spec.block_id) {
      const bid = String(spec.block_id);
      const want = doneVal === null ? !bset.has(bid) : doneVal;
      if (want) bset.add(bid); else bset.delete(bid);
      if (blockToCell.has(bid)) touchedCells.add(blockToCell.get(bid));
    }
    for (const ci of touchedCells) {
      const cBids = blocksByCell.get(ci) || [];
      if (cBids.length) {
        if (cBids.every((id) => bset.has(id))) cset.add(ci); else cset.delete(ci);
      }
      if (cellToFile.has(ci)) touchedFiles.add(cellToFile.get(ci));
    }
    if (isRepo()) {
      for (const fp of touchedFiles) {
        const fCells = cellsByFile.get(fp) || [];
        if (fCells.length) {
          if (fCells.every((ci) => cset.has(ci))) fset.add(fp); else fset.delete(fp);
        }
      }
    }
    art.seen = {
      blocks: Array.from(bset).sort(),
      cells: Array.from(cset).sort((a, b) => a - b),
      files: Array.from(fset).sort(),
    };
  }

  async function toggleSeen(spec = {}) {
    if (!art) return;
    const prev = art.seen ? JSON.parse(JSON.stringify(art.seen)) : { blocks: [], cells: [], files: [] };
    applyLocalSeen(spec);
    if (subView === 'see' && constellationInst && constellationInst.setSeen) {
      constellationInst.setSeen(art.seen);
    } else {
      renderWorkspace();
    }
    try {
      const res = await post(`/api/codex/${enc(art.id)}/seen`, spec);
      if (res && res.seen && art) {
        art.seen = res.seen;
        if (subView === 'see' && constellationInst && constellationInst.setSeen) {
          constellationInst.setSeen(art.seen);
        }
      }
    } catch (e) {
      if (art) art.seen = prev;
      if (subView === 'see' && constellationInst && constellationInst.setSeen) {
        constellationInst.setSeen(prev);
      } else {
        renderWorkspace();
      }
      toast('Could not save checkmark', { sub: String((e && e.message) || e), tone: 'coral' });
    }
  }

  function marksList() {
    return (art && Array.isArray(art.page_marks)) ? art.page_marks : [];
  }
  function markKeys() {
    return new Set(marksList().map((m) => m.key));
  }
  function jumpToMark(m) {
    if (!m || !art) return;
    if (m.block_id) { jumpToBlock(m.block_id); return; }
    jumpToCell({ cellIndex: m.cell_index, filePath: m.file || '' });
  }
  async function toggleMark(spec = {}) {
    if (!art) return;
    const prev = JSON.parse(JSON.stringify(marksList()));
    const key = spec.key || (spec.block_id ? `blk:${spec.block_id}` : (spec.cell_index != null && !isRepo() ? `cell:${spec.cell_index}` : (spec.file ? `file:${spec.file}` : `cell:${spec.cell_index}`)));
    const exists = prev.some((m) => m.key === key);
    const want = spec.marked === undefined || spec.marked === null ? !exists : !!spec.marked;
    let next = prev.filter((m) => m.key !== key);
    if (want) {
      next.unshift({
        key,
        cell_index: spec.cell_index ?? null,
        page: spec.page ?? null,
        file: spec.file || '',
        block_id: spec.block_id || '',
        label: spec.label || spec.block_id || (spec.file ? spec.file.split('/').pop() : `Cell ${spec.cell_index}`),
        ts: Date.now() / 1000,
      });
    }
    art.page_marks = next;
    if (subView === 'see' && constellationInst && constellationInst.setMarks) {
      constellationInst.setMarks(art.page_marks);
    } else {
      renderWorkspace();
    }
    try {
      const res = await post(`/api/codex/${enc(art.id)}/mark`, { ...spec, key, marked: want });
      if (res && Array.isArray(res.page_marks) && art) {
        art.page_marks = res.page_marks;
        if (subView === 'see' && constellationInst && constellationInst.setMarks) {
          constellationInst.setMarks(art.page_marks);
        }
      }
      toast(want ? `Page marked: ${(art.page_marks[0] && art.page_marks[0].label) || key}` : 'Page mark removed');
    } catch (e) {
      if (art) art.page_marks = prev;
      if (subView === 'see' && constellationInst && constellationInst.setMarks) {
        constellationInst.setMarks(prev);
      } else {
        renderWorkspace();
      }
      toast('Could not save page mark', { sub: String((e && e.message) || e), tone: 'coral' });
    }
  }

  function scrollToExact(getTarget, blockMode = 'center', flashCls = 'flash', flashMs = 1500) {
    const align = (step) => {
      const target = getTarget();
      if (!target) return;
      const cellEl = target.closest ? target.closest('.cx-cell') : null;
      if (cellEl) cellEl.style.contentVisibility = 'visible';
      target.scrollIntoView({ behavior: 'auto', block: blockMode });
      if (step === 0) {
        target.classList.add(flashCls);
        setTimeout(() => target.classList.remove(flashCls), flashMs);
        requestAnimationFrame(() => align(1));
      } else if (step === 1) {
        setTimeout(() => align(2), 90);
      } else if (cellEl) {
        // Double-check drift after surrounding cells settle, then restore content-visibility
        const mr = mainCol.getBoundingClientRect();
        const tr = target.getBoundingClientRect();
        if (tr.top < mr.top + 8 || tr.top > mr.bottom - 40) {
          target.scrollIntoView({ behavior: 'auto', block: blockMode });
        }
        cellEl.style.contentVisibility = '';
      }
    };
    requestAnimationFrame(() => align(0));
  }

  function jumpToBlock(bid) {
    hideSee();
    const b = (art.blocks || []).find((x) => x.id === bid);
    subView = 'code';
    openBlk.add(bid);
    if (b && isRepo()) openFile = fileOfCell(cellOf(b.cell_index));
    if (location.hash.startsWith('#/codex/')) history.replaceState(null, '', '#/codex');
    renderWorkspace();
    if (!document.getElementById('cx-blk-' + bid) && search) {
      search = '';
      renderWorkspace();
    }
    scrollToExact(
      () => {
        const blkEl = document.getElementById('cx-blk-' + bid);
        if (blkEl && blkEl.offsetParent !== null) return blkEl;
        const locEl = b && document.getElementById('cx-loc-' + b.start_line);
        if (locEl && locEl.offsetParent !== null) return locEl;
        return blkEl || locEl || (b && document.getElementById('cx-cell-' + b.cell_index));
      },
      'center',
      'flash',
      1500,
    );
  }

  function jumpToCell({ cellIndex, filePath } = {}) {
    hideSee();
    subView = 'code';
    const c = cellIndex != null ? cellOf(Number(cellIndex)) : null;
    const fp = filePath || fileOfCell(c);
    if (isRepo() && fp) openFile = fp;
    if (location.hash.startsWith('#/codex/')) history.replaceState(null, '', '#/codex');
    renderWorkspace();
    if (cellIndex != null && !document.getElementById('cx-cell-' + cellIndex) && search) {
      search = '';
      renderWorkspace();
    }
    scrollToExact(
      () => (cellIndex != null && document.getElementById('cx-cell-' + cellIndex)) || workspace.querySelector('.cx-file-hd, .cx-cell'),
      'start',
      'cx-flash',
      1800,
    );
  }

  function openInSee(spec = {}) {
    if (!art) return;
    if (!(art.blocks || []).length) {
      toast('SeeEverything lights up once Rachana brackets the first blocks');
      return;
    }
    const cidx = spec.cellIndex ?? spec.cell_index ?? null;
    const bid = spec.blockId || spec.block_id || '';
    const fp = spec.filePath || spec.file || '';
    if (cidx != null && !bid) {
      const hasBlocks = (art.blocks || []).some((b) => b.cell_index === Number(cidx))
        || (fp && (art.blocks || []).some((b) => (b.cell_label || '').split(' · ')[0] === fp));
      if (!hasBlocks) {
        toast('No blocks mapped for this cell yet — opening full map');
      }
    }
    const targetSpec = { cellIndex: cidx, filePath: fp, blockId: bid };
    const hashTarget = bid
      ? `#/codex/${enc(art.id)}/see/block/${enc(bid)}`
      : (cidx != null ? `#/codex/${enc(art.id)}/see/cell/${enc(String(cidx))}` : `#/codex/${enc(art.id)}/see`);
    history.replaceState(null, '', hashTarget);
    if (subView === 'see' && constellationInst && constellationInst.focusTarget) {
      constellationInst.focusTarget(targetSpec);
      return;
    }
    pendingSeeFocus = targetSpec;
    subView = 'see';
    renderWorkspace();
    requestAnimationFrame(() => {
      const st = workspace.querySelector('.se-wrap');
      if (st) st.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
  }

  function parseCodexHash() {
    const m = location.hash.match(/^#\/codex\/([^/]+)\/see(?:\/(cell|block)\/([^/?#]+))?/i);
    if (!m) return null;
    return {
      jobId: decodeURIComponent(m[1]),
      kind: m[2] ? m[2].toLowerCase() : '',
      target: m[3] ? decodeURIComponent(m[3]) : '',
    };
  }

  async function applyHashRoute() {
    const hRoute = parseCodexHash();
    if (!hRoute) return false;
    if (!art || art.id !== hRoute.jobId) {
      await loadJob(hRoute.jobId);
    }
    if (!art || art.id !== hRoute.jobId) return false;
    const spec = hRoute.kind === 'block'
      ? { blockId: hRoute.target }
      : hRoute.kind === 'cell'
        ? { cellIndex: Number(hRoute.target) }
        : {};
    if (subView === 'see' && constellationInst && constellationInst.focusTarget) {
      constellationInst.focusTarget(spec);
    } else {
      pendingSeeFocus = (spec.blockId || spec.cellIndex != null) ? spec : null;
      subView = 'see';
      renderWorkspace();
    }
    return true;
  }

  function openArtifactUrl(path) {
    const tok = getToken();
    const sep = path.includes('?') ? '&' : '?';
    window.open(tok ? `${path}${sep}token=${enc(tok)}` : path, '_blank');
  }

  // ------------------------------------------------------------ workspace

  const agentsHost = h('div');
  function paintAgents() {
    clear(agentsHost);
    if (!art) return;
    const isRunning = art.status === 'running' || art.status === 'queued';
    const hasErr = art.status === 'failed' || (art.note && art.status !== 'done' && /wait/i.test(art.note));
    if (!agentsOpen && !hasErr && !(isRunning && !cleanCode)) return;
    const ag1 = (art.agents && art.agents.line_explainer) || {};
    const ag2 = (art.agents && art.agents.architect) || {};
    const p1 = ag1.status === 'off' ? 0 : ag1.total ? Math.min(100, Math.round(((ag1.done || 0) / ag1.total) * 100)) : 0;
    const p2 = ag2.status === 'done' ? 100 : ag2.pass === 3 ? 90 : ag2.pass === 2 ? 75 : ag2.total ? Math.min(68, Math.round(((ag2.done || 0) / ag2.total) * 68)) : 5;
    // calls per seat: which GPU's model did the work ("deep" / "reader")
    const used = (u) => (u && Object.keys(u).length ? Object.entries(u).map(([k, v]) => `${k.replace(/^.*\((deep|reader)\)$/, '$1')} ×${fmtN(v)}`).join(' · ') : '');
    const card = (hue, name, sub, model, det, pct, u, state) => h('div', { class: 'cx-ag ' + (state || ''), style: { '--ag-h': hue } },
      h('div.cx-ag-top', null, h('span.cx-ag-name', null, name, h('em', null, sub)), h('span.cx-ag-model', { title: model }, model)),
      h('div.cx-ag-det', null, det),
      h('div.cx-bar-track', null, h('div.cx-bar-fill', { style: { width: pct + '%' } })),
      u ? h('div.cx-ag-used', null, 'calls: ' + u) : null);
    if (agentsOpen || (isRunning && !cleanCode)) {
      agentsHost.append(h('div.cx-agents', null,
        card('var(--sky)', ag1.name || 'Vyakhya', 'explains lines', ag1.model || '',
          ag1.status === 'off' ? 'No file is set to Lines. Open a file and press "Explain every line" to add one.' : `${ag1.detail || ag1.status || ''} · ${fmtN(ag1.done || 0)}/${fmtN(ag1.total || 0)} lines`, p1, used(ag1.used), ag1.status),
        card('var(--lilac)', ag2.name || 'Rachana', 'maps the code', ag2.model || '', ag2.detail || ag2.status || '', p2, used(ag2.used), ag2.status)));
    }
    if (hasErr) {
      agentsHost.append(h('div', { class: 'cx-note ' + (art.status === 'failed' ? 'bad' : '') }, art.error || art.note));
    }
  }

  function renderWorkspace() {
    const savedScroll = mainCol.scrollTop;
    const activeSearch = document.activeElement && document.activeElement.classList && document.activeElement.classList.contains('cx-search');
    const selStart = activeSearch ? document.activeElement.selectionStart : null;
    // Snapshot any live inline draft before clearing the workspace so typed text is never lost
    const liveTa = workspace.querySelector('.cx-idea-form.cx-inline-live .cx-idea-ta') || workspace.querySelector('.cx-idea-form .cx-idea-ta');
    const liveDraftFocus = !!(liveTa && document.activeElement === liveTa);
    const liveDraftSel = liveDraftFocus ? [liveTa.selectionStart, liveTa.selectionEnd] : null;
    if (liveTa && ideaDraft) {
      ideaDraft.text = liveTa.value;
      if (art) persistDraft(art.id, ideaDraft.key, ideaDraft.text, ideaDraft.kind);
    }
    if (markDocClickOff) { markDocClickOff(); markDocClickOff = null; }
    hideSee();
    clear(workspace);
    syncChrome();
    if (!art) {
      workspace.appendChild(h('div.cx-empty', null,
        h('div.cx-empty-t', null, 'Open any GitHub repo, notebook, or file'),
        h('div', null, 'Browse repositories and Jupyter notebooks cleanly just like GitHub — and flip Explanations ON whenever you want line-by-line walkthroughs, system maps, or dependency graphs.')));
      return;
    }
    const doc = art.doc || { cells: [], stats: {} };
    const stats = doc.stats || {};
    const repo = doc.repo || null;
    const isRunning = art.status === 'running' || art.status === 'queued';

    // --- GitHub-style top repo/document bar ---
    const ghTitle = repo
      ? h('div.cx-gh-repo-name', null,
        ICON_REPO(),
        h('a.cx-gh-owner', { href: repo.url, target: '_blank', rel: 'noopener' }, repo.owner),
        h('span.cx-gh-slash', null, '/'),
        h('a.cx-gh-repo', { href: repo.url, target: '_blank', rel: 'noopener' }, repo.repo),
        repo.ref ? h('span.cx-gh-branch', null, ICON_BRANCH(), repo.ref) : null,
        repo.sha ? h('span.cx-gh-sha.mono', null, String(repo.sha).slice(0, 7)) : null)
      : h('div.cx-gh-repo-name', null,
        doc.source_type === 'ipynb' ? ICON_NB() : ICON_FILE(),
        h('span.cx-gh-repo', null, art.title || 'Code'));

    const explainOn = !cleanCode;
    const expSwitch = h('button', {
      type: 'button',
      class: 'cx-exp-toggle' + (explainOn ? ' on' : ''),
      'aria-pressed': String(explainOn),
      title: explainOn ? 'Turn Explanations OFF for clean GitHub reading mode' : 'Turn Explanations ON to see line walkthroughs, blocks & ideas',
      onclick: () => {
        cleanCode = !cleanCode;
        store('sabha.codex.clean', cleanCode);
        renderWorkspace();
      },
    },
      h('span.cx-exp-lbl', null, explainOn ? 'Explanations' : 'GitHub mode'),
      h('span.cx-sw-track', null, h('i.cx-sw-thumb')));

    const agentPillBtn = h('button', {
      type: 'button',
      class: 'cx-gh-status-pill' + (isRunning ? ' running' : '') + (agentsOpen ? ' on' : ''),
      title: 'Show/hide Vyakhya & Rachana agent progress',
      onclick: () => { agentsOpen = !agentsOpen; paintAgents(); renderWorkspace(); },
    },
      h('span', { class: 'cx-dot ' + (art.status || '') }),
      h('span', null, isRunning ? 'Agents working…' : art.status === 'paused' ? 'Paused' : art.status === 'failed' ? 'Error' : 'Agents'));

    const zenBtn = h('button', {
      type: 'button',
      class: 'btn ghost sm' + (zenMode ? ' on' : ''),
      title: 'Zen mode — hide all sidebars & headers for distraction-free code reading (Z)',
      onclick: () => setZen(!zenMode),
    }, icon('expand', 13), h('span', null, 'Zen'));

    const openNewBtn = h('button.btn.ghost.sm', {
      title: 'Open another GitHub repo, notebook, or file',
      onclick: () => {
        intakeOpen = !intakeOpen;
        syncChrome();
        if (intakeOpen) { mainCol.scrollTo({ top: 0, behavior: 'smooth' }); ghIn.focus(); }
      },
    }, icon('plus', 13), h('span', null, intakeOpen ? 'Close' : 'Open'));

    const ghHeadRailBtn = h('button.btn.ghost.sm.cx-rail-open', {
      title: 'Show saved analyses sidebar',
      onclick: () => setRail(true),
    }, icon('panel', 14), railCount.cloneNode(true));

    workspace.appendChild(h('header.cx-gh-head', null,
      h('div.cx-gh-head-l', null, ghHeadRailBtn, ghTitle),
      h('div.cx-gh-head-r', null, expSwitch, zenBtn, agentPillBtn, openNewBtn)));

    paintAgents();
    workspace.appendChild(agentsHost);

    const searchInput = h('input.cx-search', {
      value: search,
      placeholder: cleanCode ? 'Search files or code…' : 'Search code, blocks, explanations…',
      oninput: (e) => {
        search = e.target.value;
        if (subView === 'see' && constellationInst) constellationInst.setSearch(search);
        else renderBody();
      },
    });
    const viewBtn = (id, label, count = null) => h('button', {
      class: 'cx-gh-tab' + (subView === id ? ' on' : ''),
      onclick: () => {
        if (id !== 'see' && location.hash.startsWith('#/codex/')) history.replaceState(null, '', '#/codex');
        subView = id;
        renderWorkspace();
      },
    }, h('span', null, label), count != null ? h('span.cx-gh-cnt', null, String(count)) : null);
    const actions = [];
    if (isRunning) {
      actions.push(h('button.btn.ghost.sm', { onclick: async () => { await post(`/api/codex/${enc(art.id)}/stop`); await loadJob(art.id); } }, icon('stop', 13), 'Pause'));
    } else if (art.status === 'paused' || art.status === 'failed') {
      actions.push(h('button.btn.brand.sm', { onclick: async () => { await post(`/api/codex/${enc(art.id)}/resume`); await loadJob(art.id); } }, icon('play', 13), 'Resume'));
    }
    if (!cleanCode && ['done', 'paused', 'failed'].includes(art.status) && (art.blocks || []).length) {
      actions.push(h('button.btn.ghost.sm', {
        title: 'Redo the systems and links over the blocks already found (line explanations stay)',
        onclick: async () => {
          if (!confirm('Rebuild the map? The systems and links are made again; the line explanations stay.')) return;
          await post(`/api/codex/${enc(art.id)}/remap`);
          await loadJob(art.id);
        },
      }, icon('refresh', 13), 'Remap'));
    }
    const hasLex = Object.keys(art.line_explanations || {}).length > 0;
    if (!cleanCode && hasLex) {
      let clrArmed = false, clrTimer = 0;
      const clrBtn = h('button.btn.ghost.sm', {
        title: 'Remove all generated line explanations from this codebase',
        onclick: async () => {
          if (!clrArmed) {
            clrArmed = true;
            clrBtn.classList.add('cx-arm');
            clrBtn.textContent = 'Remove all?';
            clrTimer = setTimeout(() => { clrArmed = false; clrBtn.classList.remove('cx-arm'); clrBtn.textContent = 'Clear explanations'; }, 2800);
            return;
          }
          clearTimeout(clrTimer);
          clrBtn.disabled = true;
          try {
            await post(`/api/codex/${enc(art.id)}/explanations/clear`, {});
            toast('Code explanations removed');
            await loadJob(art.id);
          } catch (e) { toast('Could not remove explanations', { sub: e.message, tone: 'coral' }); clrBtn.disabled = false; }
        },
      }, 'Clear explanations');
      actions.push(clrBtn);
    }
    let delArmed = false, delTimer = 0;
    const delBtn = h('button.btn.ghost.sm', {
      title: 'Delete this analyzed codebase',
      onclick: async () => {
        if (!delArmed) {
          delArmed = true;
          delBtn.classList.add('cx-arm');
          replace(delBtn, icon('trash', 13), 'Delete?');
          delTimer = setTimeout(() => { delArmed = false; delBtn.classList.remove('cx-arm'); replace(delBtn, icon('trash', 14)); }, 2800);
          return;
        }
        clearTimeout(delTimer);
        delBtn.disabled = true;
        await deleteJob(art.id, art.title);
      },
    }, icon('trash', 14));
    const cellsWithOut = (doc.cells || []).filter((c) => c && (c.output || (c.rich_outputs && c.rich_outputs.length)));
    const outToggleBtn = cellsWithOut.length ? h('button', {
      class: 'btn ghost sm' + (cellsWithOut.some((c) => openOut.has(c.index)) ? ' cx-clean-on' : ''),
      title: `Toggle execution outputs across ${cellsWithOut.length} cell(s)`,
      onclick: () => {
        const anyOpen = cellsWithOut.some((c) => openOut.has(c.index));
        for (const c of cellsWithOut) {
          if (anyOpen) openOut.delete(c.index); else openOut.add(c.index);
        }
        renderWorkspace();
      },
    }, icon('log', 13), `Outputs (${cellsWithOut.length})`) : null;
    actions.push(
      outToggleBtn,
      h('button.btn.ghost.sm', {
        title: 'Download portable .sabha bundle for Sabha Pocket phone app (Code + Line-by-line + SeeEverything)',
        onclick: () => openArtifactUrl(`/api/codex/${enc(art.id)}/export.sabha`),
      }, icon('download', 13), '.sabha'),
      h('button.btn.ghost.sm', { title: 'Offline HTML artifact', onclick: () => openArtifactUrl(`/api/codex/${enc(art.id)}/artifact.html`) }, 'HTML'),
      h('button.btn.ghost.sm', { onclick: () => openArtifactUrl(`/api/codex/${enc(art.id)}/artifact.json`) }, 'JSON'),
      delBtn);
    const nRel = (art.relations || []).length;
    const nNotes = (art.notes || []).length;
    const seenNow = seenSets();
    const curMarks = marksList();
    const totalTrack = (art.blocks || []).length || (doc.cells || []).filter((c) => c.cell_type !== 'markdown').length;
    const doneTrack = (art.blocks || []).length
      ? (art.blocks || []).filter((b) => seenNow.blocks.has(b.id)).length
      : (doc.cells || []).filter((c) => c.cell_type !== 'markdown' && seenNow.cells.has(Number(c.index))).length;
    let markControl = null;
    if (curMarks.length && !cleanCode) {
      const topM = curMarks[0];
      if (curMarks.length === 1) {
        markControl = h('button.cx-mark-pill', {
          title: `Jump to page mark: ${topM.label}`,
          onclick: () => jumpToMark(topM),
        }, icon('bookmark', 12), h('span', null, topM.label));
      } else {
        const pop = h('div.cx-mark-pop', { hidden: true });
        for (const m of curMarks) {
          pop.appendChild(h('div.cx-mark-pop-row', null,
            h('button.cx-mark-pop-go', { onclick: () => { pop.hidden = true; jumpToMark(m); } },
              icon('bookmark', 12), h('span', null, m.label)),
            h('button.cx-mark-pop-x', { title: 'Remove mark', onclick: (e) => { e.stopPropagation(); toggleMark({ key: m.key, marked: false }); } }, icon('x', 11))));
        }
        const wrapM = h('div.cx-mark-wrap', null,
          h('button.cx-mark-pill', {
            title: `Jump to latest page mark (${topM.label})`,
            onclick: () => jumpToMark(topM),
          }, icon('bookmark', 12), h('span', null, topM.label)),
          h('button.cx-mark-pill.more', {
            title: `${curMarks.length} page marks — click to choose`,
            onclick: (e) => { e.stopPropagation(); pop.hidden = !pop.hidden; },
          }, `+${curMarks.length - 1} ▾`),
          pop);
        const onDocClick = (e) => { if (!pop.hidden && !wrapM.contains(e.target)) pop.hidden = true; };
        document.addEventListener('click', onDocClick);
        markDocClickOff = () => document.removeEventListener('click', onDocClick);
        markControl = wrapM;
      }
    }
    workspace.classList.toggle('cx-clean', cleanCode);
    workspace.appendChild(h('div.cx-gh-nav', null,
      h('nav.cx-gh-tabs', { 'aria-label': 'Codebase views' },
        viewBtn('code', 'Code', isRepo() ? (stats.files || 0) : (stats.code_cells || stats.cells || 0)),
        viewBtn('overview', 'Overview', (art.multiblocks || []).length || null),
        viewBtn('relations', 'Relations', nRel || null),
        viewBtn('see', 'SeeEverything'),
        viewBtn('ideas', 'Ideas', nNotes || null)),
      h('div.cx-toolbar-g', null,
        markControl,
        !cleanCode && totalTrack > 0 && doneTrack > 0 ? h('span', {
          class: 'cx-done-summary' + (doneTrack >= totalTrack ? ' all' : ''),
          title: `${doneTrack} of ${totalTrack} ${(art.blocks || []).length ? 'blocks' : 'cells'} marked done`,
        }, icon('check', 12), `${doneTrack}/${totalTrack}`) : null,
        searchInput, ...actions)));

    const bodyHost = h('div');
    workspace.appendChild(bodyHost);
    const blockById = new Map((art.blocks || []).map((b) => [b.id, b]));
    const mbById = new Map((art.multiblocks || []).map((m) => [m.id, m]));
    const lex = art.line_explanations || {};
    const notesList = () => art.notes || [];
    const q = () => search.trim().toLowerCase();

    async function copyFrontierMd() {
      try {
        const tok = getToken();
        const headers = tok ? { Authorization: `Bearer ${tok}`, 'X-Sabha-Token': tok } : {};
        const r = await fetch(`/api/codex/${enc(art.id)}/ideas.md`, { headers });
        const txt = await r.text();
        if (!r.ok) throw new Error(txt || 'Export failed');
        cachedMd = txt;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(txt);
        } else {
          const ta = h('textarea', { style: { position: 'fixed', left: '-9999px' } });
          ta.value = txt; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
        }
        toast('Copied marked doc for Frontier AI');
      } catch (e) { toast('Could not copy marked doc', { sub: e.message, tone: 'coral' }); }
    }

    function bumpIdeasTabCount() {
      const n = (art.notes || []).length;
      const tabs = workspace.querySelectorAll('.cx-tab');
      for (const t of tabs) {
        if (/^Ideas\b/.test(t.textContent || '')) t.textContent = `Ideas · ${n}`;
      }
    }

    function clearComposerCellLock() {
      for (const c of bodyHost.querySelectorAll('.cx-cell.has-composer')) c.classList.remove('has-composer');
    }

    function closeActiveIdeaForm({ discardDraft = false } = {}) {
      if (discardDraft && ideaDraft && art) clearSavedDraft(art.id, ideaDraft.key);
      ideaDraft = null;
      for (const f of bodyHost.querySelectorAll('.cx-idea-form.cx-inline-live')) f.remove();
      clearComposerCellLock();
    }

    function openIdeaComposer(anchor, hostEl = null, onSavedInline = null) {
      closeActiveIdeaForm();
      const saved = art ? getSavedDraft(art.id, anchor.key) : null;
      ideaDraft = {
        ...anchor,
        text: anchor.text != null ? anchor.text : ((saved && saved.text) || ''),
        kind: anchor.kind || (saved && saved.kind) || 'idea',
      };
      if (hostEl) {
        const cellEl = hostEl.closest ? hostEl.closest('.cx-cell') : null;
        if (cellEl) cellEl.classList.add('has-composer');
        const form = renderIdeaForm(ideaDraft, (note) => {
          form.remove();
          clearComposerCellLock();
          bumpIdeasTabCount();
          if (onSavedInline) onSavedInline(note);
          flushDeferredRefresh();
        }, () => {
          form.remove();
          clearComposerCellLock();
          flushDeferredRefresh();
        });
        form.classList.add('cx-inline-live');
        hostEl.appendChild(form);
        requestAnimationFrame(() => {
          const ta = form.querySelector('.cx-idea-ta');
          if (ta) {
            ta.focus({ preventScroll: true });
            const end = ta.value.length;
            try { ta.setSelectionRange(end, end); } catch { /* ignore */ }
            const fr = form.getBoundingClientRect();
            const mr = mainCol.getBoundingClientRect();
            if (fr.bottom > mr.bottom - 12 || fr.top < mr.top + 54) {
              form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }
          }
        });
        return;
      }
      renderBody();
      requestAnimationFrame(() => {
        const ta = bodyHost.querySelector('.cx-idea-ta');
        if (ta) { ta.focus({ preventScroll: true }); ta.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); }
      });
    }

    function renderIdeaForm(anchor, onDone, onCancel) {
      const saved = art ? getSavedDraft(art.id, anchor.key) : null;
      let kind = anchor.kind || (saved && saved.kind) || 'idea';
      const kinds = [['idea', 'Idea'], ['change', 'Change'], ['bug', 'Bug'], ['question', 'Question']];
      const ta = h('textarea.cx-idea-ta', {
        rows: 3,
        spellcheck: 'false',
        placeholder: `Write your idea or requested change for ${anchor.label || 'this codebase'}…`,
      });
      ta.value = anchor.text != null ? anchor.text : ((saved && saved.text) || '');
      const syncDraft = () => {
        anchor.text = ta.value;
        anchor.kind = kind;
        if (ideaDraft && ideaDraft.key === anchor.key) {
          ideaDraft.text = ta.value;
          ideaDraft.kind = kind;
        }
        if (art) persistDraft(art.id, anchor.key, ta.value, kind);
      };
      ta.addEventListener('input', syncDraft);
      const cancelNow = () => {
        if (art) clearSavedDraft(art.id, anchor.key);
        ideaDraft = null;
        if (onCancel) onCancel(); else { renderBody(); flushDeferredRefresh(); }
      };
      const saveBtn = h('button.btn.brand.sm', {
        type: 'button',
        onclick: async () => {
          const text = ta.value.trim();
          if (!text) { ta.focus({ preventScroll: true }); return; }
          saveBtn.disabled = true;
          try {
            const note = await post(`/api/codex/${enc(art.id)}/notes`, {
              scope: anchor.scope,
              kind,
              file: anchor.file || '',
              line_start: anchor.line_start ?? null,
              line_end: anchor.line_end ?? null,
              global_line: anchor.global_line ?? null,
              block_id: anchor.block_id || '',
              text,
            });
            art.notes = [...(art.notes || []), note];
            clearSavedDraft(art.id, anchor.key);
            ideaDraft = null;
            cachedMd = '';
            toast('Idea saved to codebase');
            if (onDone) onDone(note); else { renderWorkspace(); flushDeferredRefresh(); }
          } catch (e) {
            toast('Could not save idea', { sub: e.message, tone: 'coral' });
            saveBtn.disabled = false;
          }
        },
      }, 'Save idea');
      ta.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          e.stopPropagation();
          saveBtn.click();
          return;
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          cancelNow();
          return;
        }
        // Prevent Space or any editing key from ever bubbling to scroll or global shortcuts
        if (!e.ctrlKey && !e.metaKey && !e.altKey) {
          e.stopPropagation();
        }
      });
      const kindBtns = kinds.map(([k, lbl]) => {
        const b = h('button', {
          type: 'button',
          class: 'cx-ik-b' + (k === kind ? ' on ' + k : ''),
          onmousedown: (e) => e.preventDefault(), // Keep focus inside textarea when switching kind!
          onclick: () => {
            kind = k;
            kindBtns.forEach((elB, idx) => { elB.className = 'cx-ik-b' + (kinds[idx][0] === kind ? ' on ' + kind : ''); });
            syncDraft();
            ta.focus({ preventScroll: true });
          },
        }, lbl);
        return b;
      });
      return h('div.cx-idea-form', null,
        h('div.cx-idea-fhd', null,
          h('span.cx-idea-anchor', null, anchor.label || 'Codebase idea'),
          h('div.cx-ik-row', null, ...kindBtns)),
        ta,
        h('div.cx-idea-fbar', null,
          h('span.cx-idea-hint', null, 'Ctrl/⌘+Enter to save · Esc to close · Draft auto-saved'),
          h('span.spacer'),
          h('button.btn.ghost.sm', { type: 'button', onclick: cancelNow }, 'Cancel'),
          saveBtn));
    }

    function renderInlineNoteCard(n, onDeleted) {
      const card = h('div', { class: 'cx-idea-inline k-' + (n.kind || 'idea') },
        h('div.cx-idea-in-top', null,
          h('span', { class: 'cx-ik-pill ' + (n.kind || 'idea') }, (n.kind || 'idea').toUpperCase()),
          h('span.cx-idea-in-txt', null, n.text),
          h('button.cx-idea-del', {
            title: 'Delete idea',
            onclick: async () => {
              try {
                await del(`/api/codex/${enc(art.id)}/notes/${enc(n.id)}`);
                art.notes = (art.notes || []).filter((x) => x.id !== n.id);
                cachedMd = '';
                card.remove();
                bumpIdeasTabCount();
                if (onDeleted) onDeleted();
              } catch (e) { toast('Could not delete idea', { sub: e.message, tone: 'coral' }); }
            },
          }, icon('x', 12))));
      return card;
    }

    function renderIdeasTab() {
      const wrap = h('div.cx-ideas-view');
      const notes = notesList();
      const head = h('div.cx-ideas-hd', null,
        h('div', null,
          h('h3', null, `Marked Ideas & Change Spec (${notes.length})`),
          h('div.cx-sub', null, 'Every idea you write inline on lines, blocks, or files is stored with its exact code context so you can send one marked document directly to a frontier model.')),
        h('div.cx-ideas-acts', null,
          h('button.btn.brand.sm', { disabled: !notes.length || null, onclick: () => copyFrontierMd() }, icon('copy', 13), 'Copy for Frontier AI'),
          h('button.btn.ghost.sm', { disabled: !notes.length || null, onclick: () => openArtifactUrl(`/api/codex/${enc(art.id)}/ideas.md?download=1`) }, 'Download .md'),
          h('button', {
            class: 'btn ghost sm' + (previewMd ? ' cx-clean-on' : ''),
            disabled: !notes.length || null,
            onclick: async () => {
              previewMd = !previewMd;
              if (previewMd && !cachedMd) {
                try {
                  const tok = getToken();
                  const r = await fetch(`/api/codex/${enc(art.id)}/ideas.md`, { headers: tok ? { Authorization: `Bearer ${tok}`, 'X-Sabha-Token': tok } : {} });
                  cachedMd = await r.text();
                } catch { cachedMd = ''; }
              }
              renderBody();
            },
          }, previewMd ? 'Hide preview' : 'Preview Marked Doc')));
      wrap.appendChild(head);

      // Quick codebase-wide idea composer
      wrap.appendChild(renderIdeaForm({
        key: 'codebase',
        scope: openFile ? 'file' : 'codebase',
        file: openFile || '',
        label: openFile ? `General note on ${openFile} (or this codebase)` : `General note on ${art.title}`,
      }, () => renderWorkspace()));

      if (previewMd && notes.length) {
        wrap.appendChild(h('pre.cx-md-preview', null, cachedMd || 'Loading marked doc…'));
      }

      if (!notes.length) {
        wrap.appendChild(h('div.cx-empty', null, 'No ideas written yet. Tap the + button next to any line, block, file, or SeeEverything card — or write one above.'));
        return wrap;
      }

      const grouped = new Map();
      for (const n of notes) {
        const k = n.file || '(Codebase-wide)';
        if (!grouped.has(k)) grouped.set(k, []);
        grouped.get(k).push(n);
      }
      for (const [grp, items] of grouped) {
        const sec = h('div.cx-idea-grp', null, h('div.cx-idea-grp-h', null, grp, h('span.cx-blk-span', null, `${items.length} item${items.length > 1 ? 's' : ''}`)));
        for (const n of items) {
          const span = n.line_start != null
            ? (n.line_end != null && n.line_end !== n.line_start ? `L${n.line_start}–L${n.line_end}` : `L${n.line_start}`)
            : '';
          const isEd = editingNoteId === n.id;
          let bodyEl;
          if (isEd) {
            const edTa = h('textarea.cx-idea-ta', { rows: 3 });
            edTa.value = n.text || '';
            bodyEl = h('div.cx-idea-ed', null, edTa,
              h('div.cx-idea-fbar', null, h('span.spacer'),
                h('button.btn.ghost.sm', { onclick: () => { editingNoteId = null; renderBody(); } }, 'Cancel'),
                h('button.btn.brand.sm', {
                  onclick: async () => {
                    const t = edTa.value.trim();
                    if (!t) return;
                    try {
                      const upd = await patch(`/api/codex/${enc(art.id)}/notes/${enc(n.id)}`, { text: t });
                      Object.assign(n, upd);
                      editingNoteId = null;
                      cachedMd = '';
                      toast('Idea updated');
                      renderBody();
                    } catch (e) { toast('Could not update', { sub: e.message, tone: 'coral' }); }
                  },
                }, 'Save')));
          } else {
            bodyEl = h('div.cx-idea-body', null, n.text);
          }
          sec.appendChild(h('div', { class: 'cx-idea-card k-' + (n.kind || 'idea') },
            h('div.cx-idea-card-hd', null,
              h('span', { class: 'cx-ik-pill ' + (n.kind || 'idea') }, (n.kind || 'idea').toUpperCase()),
              span ? h('span.cx-pill', null, span) : null,
              n.block_id ? h('span.cx-pill', null, `${n.block_id} ${n.block_title || ''}`.trim()) : null,
              n.system_title ? h('span.cx-blk-span', null, n.system_title) : null,
              h('span.spacer'),
              n.block_id ? h('button.btn.ghost.sm', { onclick: () => jumpToBlock(n.block_id) }, 'Open in code')
                : n.file && isRepo() ? h('button.btn.ghost.sm', { onclick: () => { openFile = n.file; subView = 'code'; renderWorkspace(); } }, 'Open file') : null,
              h('button.btn.ghost.sm', { onclick: () => { editingNoteId = isEd ? null : n.id; renderBody(); } }, isEd ? 'Close' : 'Edit'),
              h('button.btn.ghost.sm.icon', {
                title: 'Delete idea',
                onclick: async () => {
                  try {
                    await del(`/api/codex/${enc(art.id)}/notes/${enc(n.id)}`);
                    art.notes = (art.notes || []).filter((x) => x.id !== n.id);
                    cachedMd = '';
                    renderWorkspace();
                  } catch (e) { toast('Could not delete', { sub: e.message, tone: 'coral' }); }
                },
              }, icon('trash', 13))),
            bodyEl,
            n.code_snippet ? h('pre.cx-idea-snip', null, n.code_snippet) : null));
        }
        wrap.appendChild(sec);
      }
      return wrap;
    }

    function renderBody() {
      hideSee();
      clear(bodyHost);
      if (subView === 'overview') bodyHost.appendChild(renderOverview());
      else if (subView === 'relations') bodyHost.appendChild(renderRelations());
      else if (subView === 'see') bodyHost.appendChild(renderSee());
      else if (subView === 'ideas') bodyHost.appendChild(renderIdeasTab());
      else bodyHost.appendChild(isRepo() ? renderRepoCode() : renderCodeSplit());
    }

    const archCard = () => (art.architecture ? h('div.cx-arch', null,
      h('div.cx-side-h', null, 'The whole codebase'),
      h('h3', null, art.architecture.headline || art.title),
      h('p', null, art.architecture.summary || '')) : null);

    // --- Overview: systems and their blocks
    const SYS_PEEK = 6;
    function renderOverview() {
      const wrap = h('div');
      const a = archCard();
      if (a) wrap.appendChild(a);
      const mbs = art.multiblocks || [];
      if (!mbs.length) {
        wrap.appendChild(h('div.cx-empty', null, 'Rachana is still reading the code. The systems appear after its second pass.'));
        return wrap;
      }
      const grid = h('div.cx-sys-grid');
      for (const mb of mbs) {
        const kids = (mb.block_ids || []).map((bid) => blockById.get(bid)).filter(Boolean);
        const files = Array.from(new Set(kids.map((b) => (b.cell_label || '').split(' · ')[0])));
        const seenO = seenSets();
        const mbDoneCount = kids.filter((b) => seenO.blocks.has(b.id)).length;
        const outs = new Map();
        for (const r of art.relations || []) {
          const fb = blockById.get(r.from), tb = blockById.get(r.to);
          if (fb && tb && fb.multiblock_id === mb.id && tb.multiblock_id !== mb.id) outs.set(tb.multiblock_id, (outs.get(tb.multiblock_id) || 0) + 1);
        }
        grid.appendChild(h('div.cx-sys', { style: { '--h': hueOf(mb.hue) } },
          h('div.cx-sys-hd', null, h('span.cx-pill', { style: { borderColor: hueOf(mb.hue), color: hueOf(mb.hue) } }, mb.id),
            h('span.cx-blk-span', null, `${kids.length} block${kids.length === 1 ? '' : 's'}${isRepo() ? ` · ${files.length} file${files.length > 1 ? 's' : ''}` : ''}${mbDoneCount ? ` · ✓ ${mbDoneCount}/${kids.length}` : ''}`)),
          h('h4', null, mb.title),
          h('p.cx-blk-p', null, mb.core_purpose || ''),
          mb.architecture_role ? h('p.cx-blk-p.muted', null, mb.architecture_role) : null,
          mb.key_outcomes ? h('div.cx-kv', null, h('div.cx-kv-k', null, 'Produces'), mb.key_outcomes) : null,
          outs.size ? h('div.cx-sys-to', null, h('span', null, 'Feeds into'), ...Array.from(outs.entries()).map(([id, n]) => h('span.cx-pill', { style: { color: hueOf((mbById.get(id) || {}).hue) } }, `${(mbById.get(id) || {}).title || id} · ${n}`))) : null,
          isRepo() ? h('div.cx-sys-files', null, ...files.slice(0, 8).map((f) => h('button.cx-file-chip', { onclick: () => { openFile = f; subView = 'code'; renderWorkspace(); } }, f.split('/').pop())), files.length > 8 ? h('span.cx-blk-span', null, `+${files.length - 8}`) : null) : null,
          // a big system shows its first blocks; the rest open on request so the grid stays readable
          h('div.cx-tree-kids', null, (openSys.has(mb.id) ? kids : kids.slice(0, SYS_PEEK)).map((b) => h('button', {
            class: 'cx-tree-blk' + (seenO.blocks.has(b.id) ? ' is-done' : ''),
            style: { '--h': hueOf(b.hue) },
            onclick: () => jumpToBlock(b.id),
          },
            h('div.cx-tb-hd', null,
              seenO.blocks.has(b.id) ? h('span.cx-done-dot', { title: 'Done' }, icon('check', 10)) : null,
              h('span.cx-bid', null, b.id),
              h('span.cx-blk-span', null, isRepo() ? (b.cell_label || '').split('/').pop() : b.cell_label)),
            h('div.cx-tb-t', null, b.title),
            h('div.cx-tb-p', null, b.codebase_role || b.core_purpose)))),
          kids.length > SYS_PEEK ? h('button.cx-chip-b.cx-sys-more', {
            onclick: () => { if (openSys.has(mb.id)) openSys.delete(mb.id); else openSys.add(mb.id); renderBody(); },
          }, openSys.has(mb.id) ? 'Show fewer' : `Show all ${kids.length} blocks`) : null));
      }
      wrap.appendChild(grid);
      return wrap;
    }

    // --- Relations
    function renderRelations() {
      const wrap = h('div');
      const rels = art.relations || [];
      if (!rels.length) {
        wrap.appendChild(h('div.cx-empty', null, 'Relations appear when Rachana finishes its second pass.'));
        return wrap;
      }
      const nCode = rels.filter((r) => r.src === 'code' || r.src === 'both').length;
      const markedBlks = new Set();
      for (const m of marksList()) {
        if (m.block_id) markedBlks.add(String(m.block_id));
        if (m.key && m.key.startsWith('cell:') && m.cell_index != null) {
          for (const b of art.blocks || []) if (Number(b.cell_index) === Number(m.cell_index)) markedBlks.add(b.id);
        }
        if (m.key && m.key.startsWith('file:') && m.file) {
          for (const b of art.blocks || []) if ((b.cell_label || '').split(' · ')[0] === m.file) markedBlks.add(b.id);
        }
      }
      const nMarked = rels.filter((r) => markedBlks.has(r.from) || markedBlks.has(r.to)).length;
      const f = (id, label) => h('button', { class: 'cx-chip-b' + (relFilter === id ? ' on' : ''), onclick: () => { relFilter = id; renderBody(); } }, label);
      wrap.appendChild(h('div.cx-rel-bar', null,
        f('all', `All · ${rels.length}`),
        f('code', `Seen in the code · ${nCode}`),
        f('model', `The model's reading · ${rels.length - nCode}`),
        f('marks', `🔖 Page marks · ${nMarked}`),
        h('span.cx-rel-help', null, 'Solid marks are links the code itself shows (a call, a shared name). Dashed ones are the model\'s reading.')));
      const qq = q();
      const list = h('div.cx-rel-list');
      for (const r of rels) {
        const proven = r.src === 'code' || r.src === 'both';
        if (relFilter === 'code' && !proven) continue;
        if (relFilter === 'model' && proven) continue;
        if (relFilter === 'marks' && !markedBlks.has(r.from) && !markedBlks.has(r.to)) continue;
        const fb = blockById.get(r.from), tb = blockById.get(r.to);
        const text = `${r.from} ${r.to} ${r.kind} ${r.why} ${fb ? fb.title : ''} ${tb ? tb.title : ''}`.toLowerCase();
        if (qq && !text.includes(qq)) continue;
        list.appendChild(h('div', { class: 'cx-rel-row' + (proven ? ' proven' : '') },
          h('button.cx-rel-pill', { onclick: () => jumpToBlock(r.from) }, h('strong', null, r.from), fb ? ` ${fb.title}` : ''),
          h('span', { class: 'cx-rel-k k-' + r.kind }, VERB[r.kind] || r.kind),
          h('button.cx-rel-pill', { onclick: () => jumpToBlock(r.to) }, h('strong', null, r.to), tb ? ` ${tb.title}` : ''),
          h('span.cx-rel-why', null, r.why || ''),
          h('span', { class: 'cx-src ' + (r.src || 'model') }, r.src === 'code' ? 'code' : r.src === 'both' ? 'code + model' : 'model')));
      }
      wrap.appendChild(list);
      return wrap;
    }

    // --- SeeEverything
    function renderSee() {
      if (!(art.blocks || []).length) {
        return h('div.cx-empty', null, 'The map lights up as soon as Rachana brackets the first blocks.');
      }
      const focusNow = pendingSeeFocus;
      pendingSeeFocus = null;
      constellationInst = createConstellation({
        art,
        search,
        initialFocus: focusNow,
        onJumpBlock: (bid) => jumpToBlock(bid),
        onJumpCell: (info) => jumpToCell(info),
        onToggleSeen: (spec) => toggleSeen(spec),
        onToggleMark: (spec) => toggleMark(spec),
        onSaveMapAnswer: async (res) => {
          if (!art || !res) return;
          const hitLines = (res.hits || []).map((x, i) => `${i + 1}. **${x.id}** ${x.title} (${x.where})${x.why ? ` — ${x.why}` : ''}`);
          const text = `**Map Q:** ${res.q}\n\n${res.answer || ''}${hitLines.length ? '\n\n**Where to look:**\n' + hitLines.join('\n') : ''}`.trim();
          try {
            const note = await post(`/api/codex/${enc(art.id)}/notes`, {
              scope: 'codebase',
              kind: 'idea',
              text: text.slice(0, 6000),
            });
            art.notes = [...(art.notes || []), note];
            cachedMd = '';
            toast('Saved map answer to Ideas');
          } catch (e) {
            toast('Could not save map answer', { sub: (e && e.message) || String(e), tone: 'coral' });
          }
        },
        onAddIdea: (b) => {
          const c = cellOf(b.cell_index);
          const fp = fileOfCell(c);
          const off = c && isRepo() ? c.start_line - 1 : 0;
          hideSee();
          subView = 'code';
          if (isRepo() && fp) openFile = fp;
          ideaDraft = {
            key: `blk:${b.id}`,
            scope: 'block',
            file: fp,
            line_start: b.start_line - off,
            line_end: b.end_line - off,
            block_id: b.id,
            label: `${fp ? fp + ' · ' : ''}${b.id} ${b.title} (L${b.start_line - off}–L${b.end_line - off})`,
          };
          renderWorkspace();
          requestAnimationFrame(() => {
            const ta = workspace.querySelector('.cx-idea-ta');
            if (ta) { ta.focus(); ta.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
          });
        },
        ask: (question) => post(`/api/codex/${enc(art.id)}/find`, { q: question }),
      });
      return constellationInst.el;
    }

    // --- Code: a repo, one file at a time (GitHub collapsible file tree + sleek GitHub blob/notebook viewer)
    function renderRepoCode() {
      const files = (doc.repo && doc.repo.files) || [];
      const cellsByPath = new Map();
      for (const c of doc.cells || []) {
        const p = fileOfCell(c);
        if (!cellsByPath.has(p)) cellsByPath.set(p, []);
        cellsByPath.get(p).push(c);
      }
      const blocksByCell = new Map();
      for (const b of art.blocks || []) {
        if (!blocksByCell.has(b.cell_index)) blocksByCell.set(b.cell_index, []);
        blocksByCell.get(b.cell_index).push(b);
      }
      const qq = q();
      const hitFile = (path) => {
        if (!qq) return true;
        if (path.toLowerCase().includes(qq)) return true;
        return (cellsByPath.get(path) || []).some((c) =>
          (c.markdown && c.markdown.toLowerCase().includes(qq))
          || (c.lines || []).some((l) => l.text.toLowerCase().includes(qq) || ((lex[String(l.n)] || {}).detail || '').toLowerCase().includes(qq))
          || (blocksByCell.get(c.index) || []).some((b) => `${b.title} ${b.core_purpose}`.toLowerCase().includes(qq)));
      };
      const shown = files.filter((f) => hitFile(f.path));
      if (!openFile || !cellsByPath.has(openFile)) openFile = (shown[0] || files[0] || {}).path;

      // Ensure folders leading to openFile are expanded by default (plus top-level dirs if small repo)
      if (openFile) {
        const parts = openFile.split('/');
        for (let i = 1; i < parts.length; i++) repoTreeOpen.add(parts.slice(0, i).join('/'));
      }
      if (!repoTreeOpen.size && files.length <= 45) {
        for (const f of files) {
          const parts = f.path.split('/');
          if (parts.length > 1) repoTreeOpen.add(parts[0]);
        }
      }

      const side = h('aside.cx-side.cx-gh-tree');
      const tfIn = h('input.cx-tree-filter', {
        placeholder: 'Go to file…',
        value: repoTreeFilter,
        oninput: (e) => { repoTreeFilter = e.target.value; renderTreeRows(); },
      });
      side.appendChild(h('div.cx-gh-tree-top', null,
        h('div.cx-side-h', null, `Files · ${files.length}`),
        tfIn));
      const treeHost = h('div.cx-gh-tree-list');
      side.appendChild(treeHost);

      const seenR = seenSets();
      const mksR = markKeys();

      function buildFileTree(fileList) {
        const root = { name: '', path: '', dirs: new Map(), files: [] };
        for (const f of fileList) {
          const parts = f.path.split('/');
          let node = root;
          for (let i = 0; i < parts.length - 1; i++) {
            const p = parts.slice(0, i + 1).join('/');
            if (!node.dirs.has(parts[i])) node.dirs.set(parts[i], { name: parts[i], path: p, dirs: new Map(), files: [] });
            node = node.dirs.get(parts[i]);
          }
          node.files.push(f);
        }
        return root;
      }

      function renderFileBtn(f, depth, showFullPath = false) {
        const cells = cellsByPath.get(f.path) || [];
        const codeCells = cells.filter((c) => c.cell_type !== 'markdown');
        const fBlks = codeCells.flatMap((c) => blocksByCell.get(c.index) || []);
        const nb = fBlks.length;
        const doneBlks = fBlks.filter((b) => seenR.blocks.has(b.id)).length;
        const fDone = seenR.files.has(f.path) || (nb > 0 && doneBlks === nb) || (nb === 0 && codeCells.length > 0 && codeCells.every((c) => seenR.cells.has(Number(c.index))));
        const fMarked = mksR.has(`file:${f.path}`) || fBlks.some((b) => mksR.has(`blk:${b.id}`));
        const explain = codeCells.some((c) => c.explain);
        const isOpen = f.path === openFile;
        const isNb = f.path.toLowerCase().endsWith('.ipynb');
        const frag = document.createDocumentFragment();
        frag.appendChild(h('button', {
          class: 'cx-file cx-gh-f' + (isOpen ? ' on' : '') + (!cleanCode && fDone ? ' is-done' : '') + (!cleanCode && fMarked ? ' is-marked' : ''),
          style: { '--d': depth },
          title: f.path,
          onclick: () => { openFile = f.path; mdRawView = false; renderBody(); mainCol.scrollTo({ top: 0, behavior: 'smooth' }); },
        },
          !cleanCode && fDone
            ? h('span.cx-done-dot', { title: 'Seen / done' }, icon('check', 10))
            : h('span', { class: 'cx-gh-fico' + (isNb ? ' nb' : '') }, isNb ? ICON_NB() : ICON_FILE()),
          h('span.cx-file-n', null, showFullPath ? f.path : f.path.split('/').pop()),
          !cleanCode && fMarked ? h('span.cx-mark-dot', { title: 'Page marked' }, icon('bookmark', 10)) : null,
          !cleanCode && explain ? h('span.cx-file-b.lines', { title: 'Explained line by line' }, 'lines') : null,
          !cleanCode && (doneBlks > 0 || nb > 0) ? h('span.cx-file-c', null, doneBlks > 0 && !fDone ? `${doneBlks}/${nb}` : `${nb}`) : null));
        if (isOpen && !cleanCode) {
          for (const c of codeCells) for (const b of blocksByCell.get(c.index) || []) {
            const bDone = seenR.blocks.has(b.id);
            const bMarked = mksR.has(`blk:${b.id}`);
            frag.appendChild(h('button', {
              class: 'cx-blk-jump' + (bDone ? ' is-done' : '') + (bMarked ? ' is-marked' : ''),
              style: { '--h': hueOf(b.hue), paddingLeft: `${18 + depth * 12}px` },
              onclick: () => jumpToBlock(b.id),
            },
              bDone ? h('span.cx-done-dot', { title: 'Done' }, icon('check', 9)) : h('span.cx-bdot'),
              h('span.cx-bid', null, b.id),
              h('span.cx-bt', null, b.title),
              bMarked ? h('span.cx-mark-dot', { title: 'Page marked' }, icon('bookmark', 10)) : null));
          }
        }
        return frag;
      }

      function renderTreeRows() {
        clear(treeHost);
        const fq = repoTreeFilter.trim().toLowerCase();
        const visible = fq ? shown.filter((f) => f.path.toLowerCase().includes(fq)) : shown;
        if (!visible.length) { treeHost.appendChild(h('div.cx-mb-desc', null, 'No matching files.')); return; }
        if (fq || qq) {
          for (const f of visible.slice(0, 300)) treeHost.appendChild(renderFileBtn(f, 0, true));
          return;
        }
        const walk = (node, depth) => {
          const dirs = Array.from(node.dirs.values()).sort((a, b) => a.name.localeCompare(b.name));
          for (const d of dirs) {
            const isOpen = repoTreeOpen.has(d.path);
            treeHost.appendChild(h('button', {
              class: 'cx-gh-dir' + (isOpen ? ' open' : ''),
              style: { '--d': depth },
              onclick: () => { if (repoTreeOpen.has(d.path)) repoTreeOpen.delete(d.path); else repoTreeOpen.add(d.path); renderTreeRows(); },
            },
              h('span.cx-gh-chev', null, isOpen ? '▾' : '▸'),
              h('span.cx-gh-dico', null, ICON_FOLDER()),
              h('span.cx-file-n', null, d.name)));
            if (isOpen) walk(d, depth + 1);
          }
          const fls = [...node.files].sort((a, b) => a.path.localeCompare(b.path));
          for (const f of fls) treeHost.appendChild(renderFileBtn(f, depth, false));
        };
        walk(buildFileTree(visible), 0);
      }
      renderTreeRows();

      const main = h('div.cx-code-col');
      const cells = cellsByPath.get(openFile) || [];
      if (cells.some((c) => c && c._lazy)) {
        ensureFileCells(openFile);
        main.appendChild(h('div.cx-loading-card', null,
          h('div.cx-loading-track', null, h('div.cx-loading-bar')),
          h('div.cx-empty-t', null, `Loading ${(openFile || '').split('/').pop()}…`)));
        return h('div.cx-split', null, side, main);
      }
      const codeCells = cells.filter((c) => c.cell_type !== 'markdown');
      const mdCells = cells.filter((c) => c.cell_type === 'markdown');
      const fmeta = files.find((f) => f.path === openFile) || {};
      const isNotebookFile = String(openFile || '').toLowerCase().endsWith('.ipynb');
      const isMarkdownFile = /\.(md|markdown)$/i.test(String(openFile || ''));
      const explain = codeCells.some((c) => c.explain);
      const lines = codeCells.reduce((s, c) => s + (c.lines || []).length, 0);
      const ghUrl = doc.repo ? `${doc.repo.url}/blob/${doc.repo.sha}/${openFile}` : '';
      const ag1 = (art.agents && art.agents.line_explainer) || {};
      const queued = (art.explain_queue || []).some((i) => codeCells.some((c) => c.index === i));
      const fileKey = `file:${openFile}`;
      const rawFileText = isNotebookFile
        ? cells.map((c) => c.cell_type === 'markdown' ? c.markdown : (c.lines || []).map((l) => l.text).join('\n')).join('\n\n')
        : codeCells.map((c) => (c.lines || []).map((l) => l.text).join('\n')).join('\n');

      let rmExpArmed = false, rmExpTimer = 0;
      const rmExpBtn = (!cleanCode && explain) ? h('button.btn.ghost.sm', {
        title: 'Remove line explanations for this file',
        onclick: async () => {
          if (!rmExpArmed) {
            rmExpArmed = true;
            rmExpBtn.classList.add('cx-arm');
            rmExpBtn.textContent = 'Remove?';
            rmExpTimer = setTimeout(() => { rmExpArmed = false; rmExpBtn.classList.remove('cx-arm'); rmExpBtn.textContent = 'Remove explanations'; }, 2800);
            return;
          }
          clearTimeout(rmExpTimer);
          rmExpBtn.disabled = true;
          try {
            await post(`/api/codex/${enc(art.id)}/explanations/clear`, { cells: codeCells.map((c) => c.index) });
            toast(`Removed explanations for ${openFile.split('/').pop()}`);
            await loadJob(art.id);
          } catch (err) { toast('Could not remove explanations', { sub: err.message, tone: 'coral' }); rmExpBtn.disabled = false; }
        },
      }, 'Clear lines') : null;
      const skipped = (doc.repo && doc.repo.skipped_files) || [];
      if (skipped.length && !cleanCode) {
        main.appendChild(h('div.cx-note', null, `${skipped.length} picked file${skipped.length > 1 ? 's' : ''} could not be read as text (binary/minified): ${skipped.slice(0, 6).join(', ')}${skipped.length > 6 ? '…' : ''}`));
      }
      const fileBlocks = codeCells.flatMap((c) => blocksByCell.get(c.index) || []);
      const fileBlockIds = new Set(fileBlocks.map((b) => b.id));
      const fileLinks = (art.relations || []).filter((r) => fileBlockIds.has(r.from) || fileBlockIds.has(r.to)).length;
      const fileDoneBlocks = fileBlocks.filter((b) => seenR.blocks.has(b.id)).length;
      const openFileDone = seenR.files.has(openFile) || (fileBlocks.length > 0 && fileDoneBlocks === fileBlocks.length) || (fileBlocks.length === 0 && codeCells.length > 0 && codeCells.every((c) => seenR.cells.has(Number(c.index))));
      const openFileMarked = mksR.has(`file:${openFile}`);
      const fileNotesHost = h('div');

      const metaSummary = isNotebookFile
        ? `${codeCells.length} code · ${mdCells.length} markdown · ${fmtN(lines)} lines`
        : `${fmtN(lines)} lines${fmeta.lang ? ' · ' + fmeta.lang : ''}`;

      const mdSwitch = isMarkdownFile ? h('div.cx-gh-seg', null,
        h('button', { class: 'cx-gh-seg-b' + (!mdRawView ? ' on' : ''), onclick: () => { mdRawView = false; renderBody(); } }, 'Preview'),
        h('button', { class: 'cx-gh-seg-b' + (mdRawView ? ' on' : ''), onclick: () => { mdRawView = true; renderBody(); } }, 'Code')) : null;

      const blobBox = h('div', { class: 'cx-gh-blob' + (isNotebookFile ? ' is-nb' : '') });
      blobBox.appendChild(h('div', { class: 'cx-file-hd cx-gh-blob-hd' + (!cleanCode && openFileDone ? ' is-done' : '') + (!cleanCode && openFileMarked ? ' is-marked' : '') },
        h('div.cx-crumbs', null, ...String(openFile || '').split('/').map((p, i, a) => h('span', { class: i === a.length - 1 ? 'last' : '' }, p))),
        h('div.cx-file-meta', null,
          h('span.cx-blk-span', null, metaSummary),
          mdSwitch,
          h('button.btn.ghost.sm', { title: 'Copy file contents', onclick: () => copyText(rawFileText, `Copied ${String(openFile).split('/').pop()}`) }, icon('copy', 12), 'Copy'),
          h('button.cx-ai-btn-pill', {
            type: 'button',
            title: `Ask AI a doubt about ${openFile}`,
            onclick: (e) => {
              e.stopPropagation();
              openDoubtFor({
                scope: 'file',
                file: openFile,
                cell_index: codeCells[0] ? codeCells[0].index : null,
                label: openFile,
              }, e.currentTarget);
            },
          }, icon('ai', 13), h('span', null, 'Ask AI')),
          !cleanCode ? h('button', {
            class: 'cx-done-btn' + (openFileDone ? ' on' : fileDoneBlocks > 0 ? ' partial' : ''),
            title: openFileDone ? 'Marked done — click to uncheck this file' : 'Mark this file as seen / done',
            onclick: () => toggleSeen({ file: openFile, done: !openFileDone }),
          }, icon('check', 12), h('span', null, openFileDone ? 'Done' : fileDoneBlocks > 0 ? `${fileDoneBlocks}/${fileBlocks.length}` : 'Done')) : null,
          !cleanCode ? h('button', {
            class: 'cx-mark-btn-pill' + (openFileMarked ? ' on' : ''),
            title: openFileMarked ? 'Page marked — click to remove mark' : 'Page mark this file so you can jump back here',
            onclick: () => toggleMark({ file: openFile, cell_index: codeCells[0] ? codeCells[0].index : null, label: openFile.split('/').pop() }),
          }, icon('bookmark', 12), h('span', null, openFileMarked ? 'Marked' : 'Mark')) : null,
          !cleanCode && fileBlocks.length ? h('button.cx-see-btn', {
            title: `Jump directly to ${openFile} in SeeEverything (${fileBlocks.length} blocks · ${fileLinks} dependency links)`,
            onclick: () => openInSee({ filePath: openFile, cellIndex: codeCells[0] ? codeCells[0].index : null }),
          }, icon('orbit', 13), h('span', null, 'Map'), fileLinks ? h('em', null, `${fileLinks}`) : null) : null,
          !cleanCode ? h('button.btn.ghost.sm', {
            title: 'Write an idea or change note for this file',
            onclick: () => openIdeaComposer(
              { key: fileKey, scope: 'file', file: openFile, label: openFile },
              fileNotesHost,
              (note) => { fileNotesHost.appendChild(renderInlineNoteCard(note)); },
            ),
          }, '+ Idea') : null,
          !cleanCode ? (explain ? h('span.cx-file-b.lines', null, 'explained')
            : (codeCells.length ? h('button.btn.ghost.sm', {
              disabled: queued || null,
              title: 'Ask Vyakhya to explain every line of this file',
              onclick: async (e) => {
                e.target.disabled = true;
                await post(`/api/codex/${enc(art.id)}/explain`, { cells: codeCells.map((c) => c.index) });
                await loadJob(art.id);
              },
            }, icon('spark', 13), queued || (ag1.status === 'running' && codeCells.some((c) => c.explain)) ? 'Explaining…' : 'Explain lines') : null)) : null,
          rmExpBtn,
          ghUrl ? h('a.btn.ghost.sm', { href: ghUrl, target: '_blank', rel: 'noopener' }, 'GitHub ↗') : null)));

      const fileNotes = notesList().filter((n) => n.scope === 'file' && n.file === openFile);
      for (const fn of fileNotes) fileNotesHost.appendChild(renderInlineNoteCard(fn));
      if (ideaDraft && ideaDraft.key === fileKey) fileNotesHost.appendChild(renderIdeaForm(ideaDraft));
      blobBox.appendChild(fileNotesHost);

      if (isMarkdownFile && !mdRawView) {
        const mdBox = h('article.cx-gh-md.md');
        renderInto(mdBox, rawFileText);
        blobBox.appendChild(mdBox);
      } else if (isNotebookFile) {
        const nbWrap = h('div.cx-nb-body');
        for (const c of cells) {
          if (c.cell_type === 'markdown') {
            nbWrap.appendChild(renderMarkdownCell(c));
          } else {
            nbWrap.appendChild(renderCell(c, blocksByCell.get(c.index) || [], true, !cleanCode, true));
          }
        }
        blobBox.appendChild(nbWrap);
      } else {
        for (const c of cells) blobBox.appendChild(renderCell(c, blocksByCell.get(c.index) || [], true, cells.length > 1 && !cleanCode, false));
      }
      main.appendChild(blobBox);
      return h('div.cx-split', null, side, main);
    }

    // --- Code: a notebook / PDF / pasted code, every cell in order
    function renderCodeSplit() {
      const qq = q();
      const seenC = seenSets();
      const isStandaloneNb = doc.source_type === 'ipynb';
      const showSide = !cleanCode || (art.multiblocks || []).length > 0;
      const side = h('aside.cx-side');
      if (isStandaloneNb && cleanCode) {
        // Clean GitHub Table of Contents from markdown headings in the notebook!
        side.appendChild(h('div.cx-side-h', null, 'Contents'));
        const headings = (doc.cells || []).filter((c) => c.cell_type === 'markdown' && c.title);
        if (headings.length) {
          for (const hc of headings) {
            side.appendChild(h('button.cx-blk-jump', {
              onclick: () => {
                const elT = document.getElementById('cx-cell-' + hc.index);
                if (elT) elT.scrollIntoView({ behavior: 'smooth', block: 'start' });
              },
            }, h('span.cx-bt', null, hc.title)));
          }
        } else {
          side.appendChild(h('div.cx-mb-desc', null, `${stats.code_cells || stats.cells || 0} code cells`));
        }
      } else {
        side.appendChild(h('div.cx-side-h', null, 'Systems and blocks'));
        const mbs = art.multiblocks || [];
        if (mbs.length) {
          for (const mb of mbs) {
            const isOpen = openMb.has(mb.id);
            const kids = (mb.block_ids || []).map((bid) => blockById.get(bid)).filter(Boolean);
            const doneKids = kids.filter((b) => seenC.blocks.has(b.id)).length;
            side.appendChild(h('div.cx-mb-nav', { style: { '--h': hueOf(mb.hue) } },
              h('button.cx-mb-btn', { onclick: () => { if (openMb.has(mb.id)) openMb.delete(mb.id); else openMb.add(mb.id); renderBody(); } },
                h('span', { style: { color: hueOf(mb.hue), width: '14px', flex: 'none' } }, isOpen ? '▾' : '▸'),
                h('div', null, h('div.cx-mb-title', null, mb.title), h('div.cx-mb-meta', null, `${mb.id} · ${kids.length} blocks${doneKids ? ` · ✓ ${doneKids}/${kids.length}` : ''}`))),
              isOpen ? h('div.cx-mb-kids', null, kids.map((b) => {
                const bDone = seenC.blocks.has(b.id);
                return h('button', { class: 'cx-blk-jump' + (bDone ? ' is-done' : ''), style: { '--h': hueOf(b.hue) }, onclick: () => jumpToBlock(b.id) },
                  bDone ? h('span.cx-done-dot', { title: 'Done' }, icon('check', 9)) : h('span.cx-bdot'), h('span.cx-bid', null, b.id), h('span.cx-bt', null, b.title));
              })) : null));
          }
        } else if ((art.blocks || []).length) {
          side.appendChild(h('div.cx-mb-desc', null, 'Blocks so far (systems come in the second pass):'));
          for (const b of art.blocks) {
            const bDone = seenC.blocks.has(b.id);
            side.appendChild(h('button', { class: 'cx-blk-jump' + (bDone ? ' is-done' : ''), style: { '--h': hueOf(b.hue) }, onclick: () => jumpToBlock(b.id) },
              bDone ? h('span.cx-done-dot', { title: 'Done' }, icon('check', 9)) : h('span.cx-bdot'), h('span.cx-bid', null, b.id), h('span.cx-bt', null, b.title)));
          }
        } else side.appendChild(h('div.cx-mb-desc', null, 'Waiting for Rachana\'s first blocks…'));
      }

      const main = h('div.cx-code-col');
      const a = !cleanCode ? archCard() : null;
      if (a) main.appendChild(a);
      const blocksByCell = new Map();
      for (const b of art.blocks || []) {
        if (!blocksByCell.has(b.cell_index)) blocksByCell.set(b.cell_index, []);
        blocksByCell.get(b.cell_index).push(b);
      }
      const host = isStandaloneNb ? h('div.cx-gh-blob.is-nb', null, h('div.cx-nb-body')) : main;
      const targetList = isStandaloneNb ? host.firstChild : main;
      for (const cell of doc.cells || []) {
        if (cell.cell_type === 'markdown') {
          if (qq && !(cell.markdown || '').toLowerCase().includes(qq)) continue;
          targetList.appendChild(renderMarkdownCell(cell));
          continue;
        }
        const cBlocks = blocksByCell.get(cell.index) || [];
        if (qq) {
          const hit = (cell.title || '').toLowerCase().includes(qq)
            || (cell.lines || []).some((l) => l.text.toLowerCase().includes(qq) || ((lex[String(l.n)] && lex[String(l.n)].detail) || '').toLowerCase().includes(qq))
            || cBlocks.some((b) => `${b.title} ${b.core_purpose} ${b.codebase_role}`.toLowerCase().includes(qq));
          if (!hit) continue;
        }
        targetList.appendChild(renderCell(cell, cBlocks, false, !cleanCode, isStandaloneNb));
      }
      if (isStandaloneNb) main.appendChild(host);
      return showSide ? h('div.cx-split', null, side, main) : main;
    }

    function renderMarkdownCell(cell) {
      const box = h('article.cx-nb-md.md', { id: 'cx-cell-' + cell.index, 'data-cell-index': String(cell.index) });
      renderInto(box, cell.markdown || '');
      return box;
    }

    function renderRichOutputs(cell) {
      const rich = Array.isArray(cell.rich_outputs) && cell.rich_outputs.length ? cell.rich_outputs : null;
      if (!rich) return h('pre.cx-out-pre', null, cell.output || '');
      const wrap = h('div.cx-rich-outs');
      for (const ro of rich) {
        if (ro.type === 'image' && ro.data && ro.mime) {
          const src = ro.mime === 'image/svg+xml'
            ? `data:image/svg+xml;charset=utf-8,${encodeURIComponent(ro.data)}`
            : `data:${ro.mime};base64,${ro.data}`;
          wrap.appendChild(h('div.cx-out-imgwrap', null, h('img.cx-out-img', { src, alt: 'Cell output figure', loading: 'lazy' })));
        } else if (ro.type === 'markdown' && ro.text) {
          const d = h('div.cx-out-md.md');
          renderInto(d, ro.text);
          wrap.appendChild(d);
        } else if (ro.type === 'error') {
          wrap.appendChild(h('pre.cx-out-pre.cx-out-err', null, ro.text || `${ro.ename}: ${ro.evalue}`));
        } else if (ro.type === 'stream') {
          wrap.appendChild(h('pre', { class: 'cx-out-pre' + (ro.name === 'stderr' ? ' cx-out-stderr' : '') }, ro.text || ''));
        } else if (ro.text) {
          wrap.appendChild(h('pre.cx-out-pre', null, ro.text));
        }
      }
      return wrap;
    }

    function renderCell(cell, cBlocks, local, withHead, isNbCell = false) {
      const qq = q();
      const off = local ? cell.start_line - 1 : 0;
      const blockStart = new Map(cBlocks.map((b) => [b.start_line, b]));
      const subStart = new Map();
      for (const b of cBlocks) for (const sb of b.sub_blocks || []) subStart.set(sb.start_line, { sb, b });
      const blockForLine = (n) => cBlocks.find((b) => n >= b.start_line && n <= b.end_line);
      const lang = cell.language || 'python';
      const codeArea = h('div.cx-code-area');
      for (const ln of cell.lines || []) {
        const bStart = blockStart.get(ln.n);
        if (bStart) codeArea.appendChild(renderBlockBanner(bStart, mbById.get(bStart.multiblock_id), off, fileOfCell(cell)));
        const ss = subStart.get(ln.n);
        if (ss) codeArea.appendChild(h('div.cx-sub-strip', { style: { '--h': hueOf(ss.b.hue) } }, h('strong', null, `${ss.sb.id || ''} ${ss.sb.title}`), ' — ', ss.sb.purpose || ''));
        const ex = lex[String(ln.n)];
        const match = qq && (ln.text.toLowerCase().includes(qq) || (ex && (ex.detail || '').toLowerCase().includes(qq)));
        codeArea.appendChild(renderLocRow(ln, blockForLine(ln.n), ex, ln.text.trim().length > 0, match, off, cell.explain !== false, fileOfCell(cell), lang));
      }
      const cellBlockIds = new Set(cBlocks.map((b) => b.id));
      const cellLinks = (art.relations || []).filter((r) => cellBlockIds.has(r.from) || cellBlockIds.has(r.to)).length;
      const cellFilePath = fileOfCell(cell);
      const seenCell = seenSets();
      const mksCell = markKeys();
      const cDoneBlks = cBlocks.filter((b) => seenCell.blocks.has(b.id)).length;
      const cellDone = seenCell.cells.has(Number(cell.index)) || (cBlocks.length > 0 && cDoneBlks === cBlocks.length);
      const cellMarked = mksCell.has(`cell:${cell.index}`);
      const hasDraftInCell = !!(ideaDraft && (
        (ideaDraft.global_line != null && ideaDraft.global_line >= cell.start_line && ideaDraft.global_line <= cell.end_line)
        || (ideaDraft.block_id && cBlocks.some((b) => b.id === ideaDraft.block_id))
      ));
      const hasOut = !!(cell.output || (cell.rich_outputs && cell.rich_outputs.length));
      const estH = Math.max(90, 52 + (cell.lines || []).length * 22 + cBlocks.length * 42);
      const ecLabel = cell.execution_count != null ? `In [${cell.execution_count}]:` : 'In [ ]:';
      const outEcLabel = cell.execution_count != null ? `Out[${cell.execution_count}]:` : '';

      // Sleek GitHub-style notebook cell frame when rendering .ipynb!
      if (isNbCell && cleanCode) {
        const rawCellCode = (cell.lines || []).map((l) => l.text).join('\n');
        const outOpen = openOut.has(cell.index);
        const outNode = hasOut ? h('div.cx-nb-out-row', { hidden: !outOpen },
          h('div.cx-nb-prompt.out', null, outEcLabel),
          h('div.cx-nb-out-box', null, renderRichOutputs(cell))) : null;
        return h('article', {
          class: 'cx-nb-cell',
          id: 'cx-cell-' + cell.index,
          'data-cell-index': String(cell.index),
          style: { 'contain-intrinsic-size': `auto ${estH}px` },
        },
          h('div.cx-nb-in-row', null,
            h('div.cx-nb-prompt', null, ecLabel),
            h('div.cx-nb-codebox', null,
              h('div.cx-nb-float-acts', null,
                h('button.cx-nb-mini', { title: 'Copy cell code', onclick: () => copyText(rawCellCode, 'Cell copied') }, icon('copy', 12)),
                h('button.cx-nb-mini', {
                  title: 'Ask AI about this cell',
                  onclick: (e) => {
                    e.stopPropagation();
                    openDoubtFor({ scope: 'cell', cell_index: cell.index, file: cellFilePath, label: cell.title || cell.label }, e.currentTarget);
                  },
                }, icon('ai', 12))),
              codeArea)),
          outNode);
      }

      const card = h('article', {
        class: 'cx-cell' + (isNbCell ? ' is-nb-cell' : '') + (!cleanCode && cellDone ? ' is-done' : '') + (!cleanCode && cellMarked ? ' is-marked' : '') + (hasDraftInCell ? ' has-composer' : ''),
        id: 'cx-cell-' + cell.index,
        'data-cell-index': String(cell.index),
        style: { 'contain-intrinsic-size': `auto ${estH}px` },
      },
        withHead ? h('div.cx-cell-hd', null,
          h('div.cx-cell-left', null,
            h('button', {
              class: 'cx-done-chk' + (cellDone ? ' on' : cDoneBlks > 0 ? ' partial' : ''),
              title: cellDone ? `Marked done — click to uncheck ${cell.label}` : `Mark ${cell.label} as seen / done`,
              'aria-pressed': String(cellDone),
              onclick: (e) => { e.stopPropagation(); toggleSeen({ cell_index: cell.index, done: !cellDone }); },
            }, icon('check', 12)),
            h('button.cx-ai-btn', {
              type: 'button',
              title: `Ask AI a doubt about ${cell.label}${cell.title ? ' — ' + cell.title : ''}`,
              'aria-label': `Ask AI about ${cell.label}`,
              onclick: (e) => {
                e.stopPropagation();
                openDoubtFor({
                  scope: 'cell',
                  cell_index: cell.index,
                  file: cellFilePath,
                  label: `${local ? cell.label.split(' · ').pop() : cell.label}${cell.title && cell.title !== cell.label ? ' · ' + cell.title : ''}`,
                }, e.currentTarget);
              },
            }, icon('ai', 13)),
            h('button', {
              class: 'cx-mark-btn' + (cellMarked ? ' on' : ''),
              title: cellMarked ? `Page marked (${cell.label}) — click to remove mark` : `Page mark ${cell.label}${cell.page_start ? ' · p.' + cell.page_start : ''} to return here`,
              'aria-pressed': String(cellMarked),
              onclick: (e) => {
                e.stopPropagation();
                toggleMark({
                  key: `cell:${cell.index}`,
                  cell_index: cell.index,
                  page: cell.page_start ?? null,
                  file: cellFilePath,
                  label: `${local ? cell.label.split(' · ').pop() : cell.label}${cell.page_start && !local ? ' · p.' + cell.page_start : ''}`,
                });
              },
            }, icon('bookmark', 12)),
            h('span.cx-pill', null, isNbCell ? ecLabel : (local ? cell.label.split(' · ').pop() : cell.label)),
            h('span.cx-cell-title', null, cell.title),
            cDoneBlks > 0 && !cellDone ? h('span.cx-done-frac', null, `${cDoneBlks}/${cBlocks.length}`) : null),
          h('div.cx-cell-right', null,
            h('span.cx-blk-span', null, local ? `${(cell.lines || []).length} lines` : `L${cell.start_line}–L${cell.end_line} · p.${cell.page_start}`),
            hasOut ? h('button', {
              class: 'cx-out-chip' + (openOut.has(cell.index) ? ' on' : ''),
              title: `Toggle cell execution output (${cell.output_lines} lines)`,
              onclick: () => {
                if (openOut.has(cell.index)) openOut.delete(cell.index); else openOut.add(cell.index);
                const now = openOut.has(cell.index);
                const outWrap = card.querySelector('.cx-out');
                const body = card.querySelector('.cx-out-body');
                const btn = card.querySelector('.cx-out-btn');
                if (body) body.hidden = !now;
                if (btn) btn.textContent = `${now ? '▾' : '▸'} Cell Output (${cell.output_lines} lines)`;
                if (now && outWrap) outWrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                const chip = card.querySelector('.cx-out-chip');
                if (chip) chip.classList.toggle('on', now);
              },
            }, icon('log', 12), `Out · ${cell.output_lines}`) : null,
            h('button.cx-see-btn', {
              title: cBlocks.length
                ? `Direct link to ${cell.label} in SeeEverything (${cBlocks.length} block${cBlocks.length === 1 ? '' : 's'} · ${cellLinks} dependency link${cellLinks === 1 ? '' : 's'})`
                : `Open ${cell.label} in SeeEverything`,
              onclick: () => openInSee({ cellIndex: cell.index, filePath: cellFilePath }),
            }, icon('orbit', 13), h('span', null, 'SeeEverything'), cellLinks ? h('em', null, `${cellLinks}`) : null),
            cell.explain !== false ? h('button.btn.ghost.sm', {
              onclick: () => {
                const anyOpen = (cell.lines || []).some((l) => openLoc.has(l.n));
                for (const l of cell.lines || []) { if (anyOpen) openLoc.delete(l.n); else if (lex[String(l.n)]) openLoc.add(l.n); }
                renderBody();
              },
            }, 'Open all lines') : null)) : null,
        codeArea);
      if (hasOut) {
        const outOpen = openOut.has(cell.index);
        const outBody = h('div.cx-out-body', { hidden: !outOpen }, renderRichOutputs(cell));
        const outBtn = h('button.cx-out-btn', {
          onclick: () => {
            if (openOut.has(cell.index)) openOut.delete(cell.index); else openOut.add(cell.index);
            const now = openOut.has(cell.index);
            outBody.hidden = !now;
            outBtn.textContent = `${now ? '▾' : '▸'} Cell Output (${cell.output_lines} lines)`;
            const chip = card.querySelector('.cx-out-chip');
            if (chip) chip.classList.toggle('on', now);
          },
        }, `${outOpen ? '▾' : '▸'} Cell Output (${cell.output_lines} lines)`);
        card.appendChild(h('div.cx-out', null, outBtn, outBody));
      }
      return card;
    }

    function renderBlockBanner(b, mb, off, filePath) {
      const cardHost = h('div');
      const tri = h('span.cx-blk-tri', null, openBlk.has(b.id) ? '▾' : '▸');
      const blkKey = `blk:${b.id}`;
      const blkNotes = notesList().filter((n) => n.scope === 'block' && n.block_id === b.id);
      function paintCard() {
        clear(cardHost);
        const isOpen = openBlk.has(b.id);
        tri.textContent = isOpen ? '▾' : '▸';
        if (!isOpen) return;
        const kvs = [];
        if ((b.inputs || []).length) kvs.push(h('div.cx-kv', null, h('div.cx-kv-k', null, 'Takes'), b.inputs.join(', ')));
        if ((b.outputs || []).length) kvs.push(h('div.cx-kv', null, h('div.cx-kv-k', null, 'Gives'), b.outputs.join(', ')));
        if (b.output_evidence) kvs.push(h('div.cx-kv', null, h('div.cx-kv-k', null, 'Seen in the output'), b.output_evidence));
        const relEls = [];
        for (const r of b.upstream || []) relEls.push(h('button.cx-rel-pill', { onclick: () => jumpToBlock(r.id) }, `← ${VERB[r.kind] || r.kind} from `, h('strong', null, r.id), ` ${r.title}: ${r.why}`));
        for (const r of b.downstream || []) relEls.push(h('button.cx-rel-pill', { onclick: () => jumpToBlock(r.id) }, `→ ${VERB[r.kind] || r.kind} `, h('strong', null, r.id), ` ${r.title}: ${r.why}`));
        cardHost.appendChild(h('div.cx-blk-card', null,
          h('p.cx-blk-p', null, b.core_purpose || ''),
          b.codebase_role ? h('p.cx-blk-p.muted', null, h('strong', null, 'Its place in the codebase: '), b.codebase_role) : null,
          b.how ? h('p.cx-blk-p.muted', null, h('strong', null, 'How: '), b.how) : null,
          kvs.length ? h('div.cx-blk-kv-grid', null, kvs) : null,
          relEls.length ? h('div', { style: { marginTop: '8px' } }, h('div.cx-kv-k', null, 'Links'), h('div.cx-rels', null, relEls)) : null));
      }
      paintCard();
      const blkDone = seenSets().blocks.has(b.id);
      const blkMarked = markKeys().has(`blk:${b.id}`);
      const doneBtn = h('button', {
        class: 'cx-done-chk sm' + (blkDone ? ' on' : ''),
        title: blkDone ? `${b.id} marked done — click to uncheck` : `Mark ${b.id} (${b.title}) as seen / done`,
        'aria-pressed': String(blkDone),
        onclick: (e) => {
          e.stopPropagation();
          toggleSeen({ block_id: b.id, done: !blkDone });
        },
      }, icon('check', 11));
      const aiBlkBtn = h('button.cx-ai-btn.sm', {
        type: 'button',
        title: `Ask AI a doubt about ${b.id} (${b.title})`,
        'aria-label': `Ask AI about ${b.id}`,
        onclick: (e) => {
          e.stopPropagation();
          openDoubtFor({
            scope: 'block',
            cell_index: b.cell_index,
            block_id: b.id,
            file: filePath || '',
            label: `${b.id} · ${b.title}`,
          }, e.currentTarget);
        },
      }, icon('ai', 12));
      const markBlkBtn = h('button', {
        class: 'cx-mark-btn sm' + (blkMarked ? ' on' : ''),
        title: blkMarked ? `Page marked (${b.id}) — click to remove mark` : `Page mark ${b.id} (${b.title})`,
        'aria-pressed': String(blkMarked),
        onclick: (e) => {
          e.stopPropagation();
          toggleMark({ key: `blk:${b.id}`, block_id: b.id, cell_index: b.cell_index, file: filePath || '', label: `${b.id} ${b.title}` });
        },
      }, icon('bookmark', 11));
      const mapBtn = h('button.cx-blk-map', {
        title: `Open ${b.id} (${b.title}) directly in SeeEverything to trace its dependencies`,
        onclick: (e) => {
          e.stopPropagation();
          openInSee({ blockId: b.id });
        },
      }, icon('orbit', 12), 'Map');
      let blkNoteCount = blkNotes.length;
      const syncBlkIdeaBtn = () => { ideaBtn.textContent = blkNoteCount ? `+ Idea (${blkNoteCount})` : '+ Idea'; };
      let bannerEl = null;
      const ideaBtn = h('button.cx-blk-idea', {
        title: `Write an idea for ${b.id} ${b.title}`,
        onclick: (e) => {
          e.stopPropagation();
          openIdeaComposer({
            key: blkKey, scope: 'block', file: filePath || '', block_id: b.id,
            line_start: b.start_line - off, line_end: b.end_line - off,
            label: `${filePath ? filePath + ' · ' : ''}${b.id} ${b.title} (L${b.start_line - off}–L${b.end_line - off})`,
          }, bannerEl, (note) => {
            blkNoteCount += 1;
            syncBlkIdeaBtn();
            bannerEl.appendChild(renderInlineNoteCard(note, () => { blkNoteCount = Math.max(0, blkNoteCount - 1); syncBlkIdeaBtn(); }));
          });
        },
      }, blkNoteCount ? `+ Idea (${blkNoteCount})` : '+ Idea');
      bannerEl = h('div', { class: 'cx-blk-banner' + (blkDone ? ' is-done' : '') + (blkMarked ? ' is-marked' : ''), id: 'cx-blk-' + b.id, style: { '--h': hueOf(b.hue) } },
        h('div.cx-blk-row', null,
          doneBtn,
          aiBlkBtn,
          markBlkBtn,
          h('button.cx-blk-hd', { onclick: () => { if (openBlk.has(b.id)) openBlk.delete(b.id); else openBlk.add(b.id); paintCard(); } },
            tri,
            h('span.cx-pill', { style: { borderColor: hueOf(b.hue), color: hueOf(b.hue) } }, b.id),
            h('span.cx-blk-name', null, b.title),
            h('span.cx-blk-span', null, `L${b.start_line - off}–L${b.end_line - off}`),
            mb ? h('span.cx-pill.cx-blk-mb', null, mb.title) : null),
          mapBtn,
          ideaBtn),
        cardHost,
        ...blkNotes.map((bn) => renderInlineNoteCard(bn, () => { blkNoteCount = Math.max(0, blkNoteCount - 1); syncBlkIdeaBtn(); })),
        ideaDraft && ideaDraft.key === blkKey ? renderIdeaForm(ideaDraft) : null);
      return bannerEl;
    }

    function renderLocRow(ln, blk, ex, hasText, match, off, explainable, filePath, lang = 'python') {
      const localN = ln.n - off;
      const lineKey = `line:${ln.n}`;
      const lineNotes = notesList().filter((n) => n.scope === 'line' && n.global_line === ln.n);
      const row = h('div', {
        id: 'cx-loc-' + ln.n,
        class: 'cx-loc' + (match ? ' match' : '') + (lineNotes.length ? ' has-idea' : ''),
        'data-gline': String(ln.n),
        'data-lline': String(localN),
        'data-file': filePath || '',
        'data-blk': blk ? blk.id : '',
        style: { '--h': blk ? hueOf(blk.hue) : 'transparent' },
      });
      const rail = h('div.cx-loc-rail');
      const num = h('div.cx-loc-num', null, String(localN));
      let lineNoteCount = lineNotes.length;
      const syncLineNoteBtn = () => {
        noteBtn.classList.toggle('on', lineNoteCount > 0);
        noteBtn.textContent = lineNoteCount ? String(lineNoteCount) : '+';
        noteBtn.title = lineNoteCount ? `${lineNoteCount} idea(s) on L${localN} — add another` : `Write an idea on L${localN}`;
        row.classList.toggle('has-idea', lineNoteCount > 0);
      };
      const noteBtn = h('button', {
        class: 'cx-loc-note-btn' + (lineNoteCount ? ' on' : ''),
        title: lineNoteCount ? `${lineNoteCount} idea(s) on L${localN} — add another` : `Write an idea on L${localN}`,
        onclick: (e) => {
          e.stopPropagation();
          openIdeaComposer({
            key: lineKey, scope: 'line', file: filePath || '',
            line_start: localN, line_end: localN, global_line: ln.n,
            block_id: blk ? blk.id : '',
            label: `${filePath ? filePath + ' · ' : ''}L${localN}${blk ? ` (${blk.id} ${blk.title})` : ''}`,
          }, row, (note) => {
            lineNoteCount += 1;
            syncLineNoteBtn();
            row.appendChild(renderInlineNoteCard(note, () => { lineNoteCount = Math.max(0, lineNoteCount - 1); syncLineNoteBtn(); }));
          });
        },
      }, lineNoteCount ? String(lineNoteCount) : '+');
      const code = h('div.cx-loc-code', null, ...syntaxNodes(ln.text || ' ', lang), cleanCode ? null : noteBtn);
      if (!hasText || !explainable) {
        row.append(rail, num, h('div.cx-tri-gap'), code);
        for (const n of lineNotes) row.appendChild(renderInlineNoteCard(n, () => { lineNoteCount = Math.max(0, lineNoteCount - 1); syncLineNoteBtn(); }));
        if (ideaDraft && ideaDraft.key === lineKey) row.appendChild(renderIdeaForm(ideaDraft));
        return row;
      }
      let drawerEl = null;
      const isOpen = () => openLoc.has(ln.n);
      const triBtn = h('button', {
        class: 'cx-tri' + (isOpen() ? ' open' : '') + (!ex ? ' pending' : ''),
        title: ex ? ex.short : 'Vyakhya has not reached this line yet',
        'aria-expanded': String(isOpen()),
        onclick: () => { if (!ex) return; if (openLoc.has(ln.n)) openLoc.delete(ln.n); else openLoc.add(ln.n); sync(); },
      }, isOpen() ? '▾' : '▸');
      function sync() {
        const op = isOpen() && !!ex;
        triBtn.textContent = op ? '▾' : '▸';
        triBtn.classList.toggle('open', op);
        triBtn.setAttribute('aria-expanded', String(op));
        if (op && !drawerEl) {
          drawerEl = h('div.cx-loc-drawer', null, h('div.cx-loc-sh', null, ex.short || '', h('span.cx-pill', null, ex.role || 'compute')), h('div.cx-loc-dt', null, ex.detail || ''));
          row.appendChild(drawerEl);
        } else if (!op && drawerEl) { drawerEl.remove(); drawerEl = null; }
      }
      row.append(rail, num, triBtn, code);
      sync();
      for (const n of lineNotes) row.appendChild(renderInlineNoteCard(n, () => { lineNoteCount = Math.max(0, lineNoteCount - 1); syncLineNoteBtn(); }));
      if (ideaDraft && ideaDraft.key === lineKey) row.appendChild(renderIdeaForm(ideaDraft));
      return row;
    }

    renderBody();
    if (zenMode) renderZenFab();
    mainCol.scrollTop = savedScroll;
    if (activeSearch) {
      searchInput.focus({ preventScroll: true });
      if (selStart != null) try { searchInput.setSelectionRange(selStart, selStart); } catch { /* ignore */ }
    } else if (liveDraftFocus) {
      const restoredTa = bodyHost.querySelector('.cx-idea-ta');
      if (restoredTa) {
        restoredTa.focus({ preventScroll: true });
        if (liveDraftSel) try { restoredTa.setSelectionRange(liveDraftSel[0], liveDraftSel[1]); } catch { /* ignore */ }
      }
    }
  }

  subscribe('codex', (ev) => {
    if (!active) return;
    if (ev && ev.type === 'codex.ask_delta') return;
    scheduleRefresh();
  });
  subscribe('reset', () => {
    if (!active) return;
    if (hasOpenComposer()) { deferredRefresh = true; return; }
    refreshList();
  });

  setSource(source);
  paintSeats();

  addEventListener('keydown', (e) => {
    if (!active || !art || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target && (e.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName))) return;
    if (e.key === 'z' || e.key === 'Z') { e.preventDefault(); setZen(!zenMode); }
    else if (zenMode && e.key === 'Escape') { e.preventDefault(); setZen(false); }
  });

  function setActive(on) {
    active = !!on;
    if (!active) {
      if (zenMode) setZen(false);
      hideSee();
    }
    if (active) {
      refreshList().then(() => applyHashRoute());
      if (subView === 'see' && art && !constellationInst) renderWorkspace();
    }
  }

  async function openJob(id) {
    if (!id) return;
    selectedId = id;
    await refreshList();
    await loadJob(id);
  }

  function getContext() {
    if (!art) {
      const first = jobs && jobs[0];
      return { jobId: first ? first.id : null, jobTitle: first ? first.title : '', subView, file: '', blockId: '', blockTitle: '', lineStart: null, globalLine: null, notesCount: (first && first.counts && first.counts.notes) || 0 };
    }
    let file = openFile || '';
    let blockId = '';
    let blockTitle = '';
    let lineStart = null;
    let globalLine = null;
    if (subView === 'code' && active) {
      // O(1) hit-test at the reading line (never iterate 5,000 .cx-loc rows with getBoundingClientRect!)
      const mr = mainCol.getBoundingClientRect();
      const sampleX = mr.left + Math.min(mr.width * 0.5, 420);
      const baseY = mr.top + Math.min(180, mr.height * 0.28);
      let best = null;
      for (const dy of [0, 32, -32, 72, 120]) {
        const y = Math.max(mr.top + 8, Math.min(mr.bottom - 8, baseY + dy));
        const hit = document.elementFromPoint(sampleX, y);
        const loc = hit && hit.closest ? hit.closest('.cx-loc') : null;
        if (loc && workspace.contains(loc)) { best = loc; break; }
      }
      if (best) {
        if (best.dataset.file) file = best.dataset.file;
        if (best.dataset.blk) blockId = best.dataset.blk;
        if (best.dataset.lline) lineStart = Number(best.dataset.lline);
        if (best.dataset.gline) globalLine = Number(best.dataset.gline);
      }
    }
    if (!file && art.doc && art.doc.cells && art.doc.cells[0]) {
      file = fileOfCell(art.doc.cells[0]);
    }
    if (blockId) {
      const b = (art.blocks || []).find((x) => x.id === blockId);
      if (b) blockTitle = b.title || '';
    }
    return {
      jobId: art.id,
      jobTitle: art.title || '',
      subView,
      file,
      blockId,
      blockTitle,
      lineStart,
      globalLine,
      notesCount: (art.notes || []).length,
    };
  }

  async function jumpToLocation(loc = {}) {
    if (!art && selectedId) await loadJob(selectedId);
    if (!art && jobs.length) await loadJob(jobs[0].id);
    if (!art) return false;
    const targetSub = loc.sub_view || loc.subView || 'code';
    if (targetSub === 'see') {
      const bid = loc.block_id || loc.blockId || '';
      const cidx = loc.cell_index ?? loc.cellIndex ?? null;
      const fp = loc.file || loc.filePath || '';
      openInSee({ blockId: bid, cellIndex: cidx, filePath: fp });
      return true;
    }
    if (['overview', 'relations', 'ideas'].includes(targetSub)) {
      hideSee();
      subView = targetSub;
      renderWorkspace();
      return true;
    }
    hideSee();
    subView = 'code';
    const bid = loc.block_id || loc.blockId || '';
    let fp = loc.file || '';
    let gline = loc.global_line || loc.globalLine || null;
    if (!fp && bid) {
      const b = (art.blocks || []).find((x) => x.id === bid);
      if (b) {
        fp = fileOfCell(cellOf(b.cell_index));
        if (!gline) gline = b.start_line;
      }
    }
    if (fp && isRepo()) openFile = fp;
    if (bid) openBlk.add(bid);
    if (!gline && loc.line && fp) {
      const c = ((art.doc && art.doc.cells) || []).find((x) => fileOfCell(x) === fp);
      if (c) gline = Number(loc.line) + (isRepo() ? c.start_line - 1 : 0);
    }
    renderWorkspace();
    scrollToExact(
      () => (gline && document.getElementById('cx-loc-' + gline))
        || (bid && document.getElementById('cx-blk-' + bid))
        || workspace.querySelector('.cx-file-hd, .cx-cell'),
      'center',
      'cx-flash',
      2000,
    );
    return true;
  }

  async function refreshActiveJob() {
    if (selectedId) await loadJob(selectedId);
    await refreshList();
  }

  function toTop() {
    mainCol.scrollTo({ top: 0, behavior: 'smooth' });
  }

  return { el, setActive, openJob, toTop, getContext, jumpToLocation, refreshActiveJob };
}
