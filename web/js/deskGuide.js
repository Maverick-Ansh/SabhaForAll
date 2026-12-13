// Source checks and human decisions are deliberately separate.
import { h, icon, replace, setText } from './dom.js';
import { get, post, enc, getToken } from './api.js';

const CHECKS = {
  'Repeated row': ['The same values occur twice. A repeated row may be a legitimate second transaction.',
    'Compare both row numbers against the invoice, posting date and payment reference.',
    'Confirm whether these are separate events before changing any ledger.'],
  'Missing value': ['A cell in a named column is blank. A blank may mean unknown, pending or not applicable.',
    'Use the other cells on this row to find the original record and confirm what belongs here.',
    'Ask the record owner if the blank is intentional. Never assume it is zero.'],
  'Cell error': ['The original spreadsheet stores an Excel error here.',
    'Inspect the formula and its input cells in the original workbook.', 'Recalculate in a trusted copy and compare the affected totals.'],
  'Sheet check': ['The original sheet was counted separately from the imported table.',
    'Check the header row, blank columns and repeated rows. Formulas are read as text.',
    'Investigate any difference before using totals. Matching counts do not prove the entries are correct.'],
  Deadline: ['This passage may set a deadline.', 'Check who the deadline applies to and what starts the clock.',
    'Confirm the year, exceptions and any later amendments before scheduling action.'],
  Risk: ['This passage describes a possible risk.', 'Check the surrounding paragraphs for conditions and exclusions.',
    'Confirm whether the condition applies here and record who should investigate.'],
  Decision: ['This wording may record a decision.', 'Check who approved it, when it took effect and whether it was superseded.',
    'Compare it with the signed or final version.'],
  Action: ['This passage may assign work.', 'Find the responsible person, required action and timing.',
    'Confirm what evidence would show completion.'],
  Coverage: ['Desk could not fully check this source.', 'Inspect the original for scans, images, missing pages or unreadable text.',
    'If necessary, upload an OCR or corrected copy and start a new review.'],
  Row: ['These values come from the original worksheet.', 'Match the row identifier to a supporting record.',
    'Check units, period and any formulas before relying on the values.'],
};
const fallback = ['Desk located text relevant to this review.', 'Read the highlighted text with its surrounding context.',
  'Check names, dates, units and exceptions in the original. A text match alone cannot verify an interpretation.'];
const labels = { open: 'Open', 'follow-up': 'Follow-up', reviewed: 'Reviewed' };
const option = (v, title, current) => h('option', { value: v, selected: current === v }, title);
const count = n => n.toLocaleString();

function targetCell(item, query) {
  const match = /^(?:(.+)!)?([a-z]{1,3})([1-9][0-9]*)$/i.exec(query);
  if (!match || !item.record || +match[3] !== item.row) return '';
  const col = match[2].toUpperCase();
  return item.record.some(cell => cell[0] === col) ? col : '';
}

function evidence(item, query) {
  if (item.record) {
    const target = targetCell(item, query);
    const rows = item.prior ? [item.prior, item.row] : [item.row];
    return h('div.dg-table', { tabindex: 0 }, h('table', null,
      h('thead', null, h('tr', null, h('th', null, 'Row'),
        item.record.map(([col, field]) => h('th', null, col + ' · ' + field)))),
      h('tbody', null, rows.map(n => h('tr', null, h('th', { scope: 'row' }, n),
        item.record.map(([col, , value]) => h('td', {
          class: (target ? target === col : col === item.col || n === item.row && item.prior) ? 'dg-mark' : '',
          title: item.sheet + '!' + col + n,
        }, value ?? 'Blank')))))));
  }
  const text = item.context || item.detail;
  const needle = item.quote || query;
  const i = needle ? text.toLowerCase().indexOf(needle.toLowerCase()) : -1;
  if (i < 0) return h('p.dg-context', null, text);
  return h('p.dg-context', null, i > 380 ? '… ' : '', text.slice(Math.max(0, i - 380), i),
    h('mark', null, text.slice(i, i + needle.length)), text.slice(i + needle.length, i + needle.length + 380),
    text.length > i + needle.length + 380 ? ' …' : '');
}

export function paintGuide(body, detail, preset = {}) {
  const base = '/api/desk/jobs/' + enc(detail.job.id) + '/guide';
  const token = 'token=' + enc(getToken() || '');
  const overview = h('div.dg-summary', { role: 'status' });
  const rows = h('div.dg-list');
  const panel = h('div.card.dg-detail');
  const footer = h('div.dg-pager');
  let page = 0, sequence = 0, selected = 0, debounce, choices, choicesTotal = 0, source = preset.source || '';
  const drafts = new Map();
  const query = h('input.input', { type: 'search', placeholder: 'Search text, invoice IDs or cells…',
    'aria-label': 'Search original evidence', value: preset.query || '', oninput: () => {
      clearTimeout(debounce); debounce = setTimeout(reset, 350);
    } });
  const kind = h('select.input', { 'aria-label': 'Evidence type', onchange: reset }, option('', 'All checks'));
  const state = h('select.input', { 'aria-label': 'Review status', onchange: reset }, option('', 'Any status'),
    Object.entries(labels).map(([k, v]) => option(k, v)));
  const scope = h('button.btn.sm', { hidden: !source, onclick: () => { source = ''; scope.hidden = true; reset(); } },
    (detail.sources.find(r => r.id === source)?.name || '') + ' ×');
  const controls = h('div.dg-controls', null, query, kind, state, scope,
    h('button.btn.sm', { onclick: () => {
      source = ''; scope.hidden = true; kind.value = state.value = query.value = ''; reset();
    } }, 'Reset'));
  const workspace = h('div.dg-work', null, h('div.card.dg-queue', null, rows, footer), panel);
  // Up and down walk the queue from the keyboard, the way a list should.
  rows.addEventListener('keydown', e => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
    const at = document.activeElement?.closest?.('.dg-item') || rows.querySelector('[aria-pressed="true"]');
    const to = at && (e.key === 'ArrowDown' ? at.nextElementSibling : at.previousElementSibling);
    if (!to) return;
    e.preventDefault();
    to.focus();
    show(+to.dataset.key);
  });
  const log = h('a.btn.sm', { href: base + '/log?' + token, hidden: true }, icon('down', 14), 'Review log');
  body.append(h('div.dg-intro', null, h('div', null, h('h3', null, 'Review guide'), overview), log),
    controls, workspace);

  function reset() { page = 0; load(); }
  async function load(retry = false, prefer = 0) {
    const ticket = ++sequence;
    const args = new URLSearchParams({ q: query.value, kind: kind.value || (!choices ? preset.kind || '' : ''),
      state: state.value, offset: String(page), source: String(source) });
    try {
      const data = await (retry ? post(base) : get(base + '?' + args));
      if (ticket !== sequence || !body.isConnected) return;
      if (data.status === 'building') {
        setText(overview, 'Checking originals · ' + data.done + ' of ' + data.total);
        replace(rows, h('p.dk-hint', null, 'Locating passages and cells. You can leave this tab while checks run.'));
        setTimeout(() => { if (body.isConnected && ticket === sequence) load(); }, 2500);
        return;
      }
      if (data.status !== 'ready') throw new Error('Unable to check originals.');
      log.hidden = false;
      if (!choices) {
        choices = data.groups;
        for (const [k, n] of Object.entries(choices)) kind.append(option(k, k + ' · ' + count(n), preset.kind));
        if (preset.kind && !choices[preset.kind]) kind.append(option(preset.kind, preset.kind, preset.kind));
      }
      setText(overview, Object.entries(labels).map(([k, title]) => count(data.counts[k] || 0) + ' ' + title.toLowerCase()).join(' · '));
      const items = data.items;
      choicesTotal = data.total;
      if (!items.length && page) { page = Math.max(0, page - 30); return load(); }
      replace(rows, items.map(r => h('button.dg-item', { dataset: { key: r.id }, onclick: () => show(r.id, true) },
        h('span.dg-line', null, h('b', null, r.kind), h('small', { class: r.state }, labels[r.state])),
        h('strong', null, r.title), h('span.dk-hint', null, r.name + ' · ' + r.location))));
      rows.scrollTop = 0;
      replace(footer, h('button.btn.sm', { disabled: !page, onclick: () => { page -= 30; load(); } }, 'Previous'),
        h('span.dk-hint', null, data.total ? (page + 1) + '–' + (page + items.length) + ' of ' + count(data.total) : 'No results'),
        h('button.btn.sm', { disabled: page + items.length >= data.total, onclick: () => { page += 30; load(); } }, 'Next'));
      if (items.length) show(items.find(x => x.id === prefer)?.id || items[0].id);
      else { selected = 0; replace(panel, h('p.dk-empty', null, 'No matches. Change the search or reset the filters.')); }
    } catch (e) {
      if (ticket === sequence) replace(overview, h('span.dk-cloud-err', null, e.message),
        h('button.btn.sm', { onclick: () => load(true) }, 'Retry checks'));
    }
  }
  async function show(id, scroll = false) {
    selected = id;
    const ticket = sequence;
    for (const el of rows.children) el.setAttribute('aria-pressed', String(+el.dataset.key === id));
    replace(panel, h('p.dk-hint', null, 'Checking source version…'));
    if (scroll && window.innerWidth <= 760) panel.scrollIntoView({ block: 'start' });
    try {
      const r = await get(base + '/' + id);
      if (id !== selected || ticket !== sequence) return;
      const col = targetCell(r, query.value.trim());
      const address = col ? r.sheet + '!' + col + r.row : r.location;
      const isBlank = col && r.record.find(cell => cell[0] === col)?.[2] == null;
      const tips = CHECKS[isBlank ? 'Missing value' : r.kind] || fallback;
      const note = h('textarea.textarea', { rows: 2, maxlength: 1500, 'aria-label': 'Review note',
        value: drafts.get(id) ?? r.note, placeholder: 'What did you check? Who should follow up?',
        oninput: () => drafts.set(id, note.value) });
      const feedback = h('span.dk-cloud-err', { role: 'status' });
      const actions = h('div.dg-actions');
      for (const [key, label] of [['reviewed', 'Mark reviewed'], ['follow-up', 'Follow up'], ['open', 'Reopen']]) {
        if (key === 'open' && r.state === key) continue;
        actions.append(h('button.btn.sm', {
          class: key === 'reviewed' ? 'brand' : '', disabled: !r.current && key === 'reviewed',
          onclick: async () => {
            if (key === 'follow-up' && !note.value.trim()) {  // say so here, before a round trip refuses it
              setText(feedback, 'Add a note first: what needs following up, and who should do it?');
              note.focus();
              return;
            }
            const next = rows.querySelector('[aria-pressed="true"]')?.nextElementSibling;
            for (const b of actions.children) b.disabled = true;
            try {
              await post(base + '/' + id + '/decision', { state: key, note: note.value,
                revision: r.revision, fingerprint: r.fingerprint });
              drafts.delete(id);
              if (ticket === sequence && selected === id) {
                if (key === 'reviewed' && !next && !state.value && page + 30 < choicesTotal) page += 30;
                await load(false, key === 'reviewed' ? +next?.dataset.key || id : id);
              }
            } catch (e) {
              setText(feedback, e.message);
              for (const b of actions.children) b.disabled = !r.current && b.classList.contains('brand');
            }
          },
        }, r.state === key ? 'Save note' : label));
      }
      const reply = h('p.dg-answer', { role: 'status' });
      const ask = h('input.input', { placeholder: 'What should I check against this?', maxlength: 500, 'aria-label': 'Question about this item' });
      const submit = h('button.btn.sm', { disabled: !r.current, type: 'submit' }, 'Ask agent');
      const form = h('form.dg-ask', { onsubmit: async e => {
        e.preventDefault();
        if (submit.disabled) return;
        submit.disabled = true; setText(reply, 'Reading this item…');
        try {
          const res = await post(base + '/' + id + '/explain', { question: (col ? "Focus on " + address + ". " : "") + ask.value });
          setText(reply, res.answer);
        } catch (err) { setText(reply, err.message); }
        submit.disabled = false;
      } }, ask, submit);
      replace(panel,
        h('div.dg-line', null, h('span.dk-hint', null, r.kind + ' · ' + labels[r.state]),
          h('span.dk-tag', { class: r.current && r.priority > 0 ? 'ok' : 'dk-issue' }, r.current ? r.proof : 'Source changed')),
        h('h3', null, r.name), h('div.dg-address', null, h('code', null, address),
          h('button.btn.sm', { onclick: async e => {
            const b = e.currentTarget;
            const textOut = r.name + ' · ' + address;
            try { await navigator.clipboard.writeText(textOut); setText(b, 'Copied'); }
            catch {  // no clipboard API (a plain-http link): the old copy command still works
              const t = h('textarea', { readonly: true, style: 'position:fixed;opacity:0' });
              t.value = textOut; document.body.append(t); t.select();
              const ok = document.execCommand('copy'); t.remove();
              setText(b, ok ? 'Copied' : 'Select the address to copy');
            }
            setTimeout(() => setText(b, 'Copy location'), 1800);
          } }, 'Copy location'),
          r.current ? h('a.btn.sm', { href: '/api/drive/file/' + enc(r.name) + '?' + token }, icon('down', 13), 'Original') : null),
        !r.current ? h('p.dk-cloud-err', null, 'This is saved evidence. Check the latest source and run a new review before marking it reviewed.') : null,
        evidence(r, query.value.trim()),
        col && r.kind === 'Row' ? h('div.dk-hint', null, 'Review decisions for this search result apply to the full row.') : null,
        h('div.dg-checks', null, h('b', null, 'How to verify'), h('p', null, tips[0]),
          h('ol', null, tips.slice(1).map(t => h('li', null, t)))),
        form, h('div.dk-hint', null, 'Sends this item to the configured model. Check its interpretation against the original.'), reply,
        note, actions, feedback,
        r.history.length ? h('details', null, h('summary', null, 'Review history'),
          r.history.map(v => h('p.dk-hint', null, new Date(v.changed * 1000).toLocaleString() + ' · ' + labels[v.state] + ' · ' + v.note))) : null);
      const current = rows.querySelector('[aria-pressed="true"]');
      if (current && current.offsetTop + current.offsetHeight > rows.scrollTop + rows.clientHeight) {
        rows.scrollTop = current.offsetTop + current.offsetHeight - rows.clientHeight;
      }
      const mark = panel.querySelector('.dg-mark');
      if (mark) mark.closest('.dg-table').scrollLeft = Math.max(0, mark.offsetLeft - 130);
    } catch (e) { if (selected === id) replace(panel, h('p.dk-cloud-err', null, e.message)); }
  }
  load();
}
