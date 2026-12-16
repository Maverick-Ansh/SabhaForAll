// Sabha Lotus Hover Sidebar: hover over the Sabha icon (or tap on mobile) to slide out
// ALL Sabha modes (Code, Research, Desk, Talk, Work, Council, Watch, Nirmana) and their sub-parts
// (including persistent HF Cloud Codex artifacts, Research Library, Desk jobs, Talk threads, Missions, Councils).

import { h, icon, clear } from './dom.js';
import { get, post } from './api.js';
import { subscribe, getState } from './store.js';
import { nav } from './nav.js';

export function createArchive({ onCount } = {}) {
  let open = false;
  let pinned = false;
  let syncing = false;
  let filter = '';
  let closeTimer = 0;
  let data = { codex: [], studies: [], web_research: [], research: [], desk: [], drive: [], cloud: {} };
  const expanded = new Set(['codex', 'web_research', 'research', 'talk', 'desk', 'council']);

  const scrim = h('div.ar-scrim', { onclick: () => setOpen(false, true) });
  const syncBtn = h('button.btn.ghost.sm', { title: 'Sync cloud archive', onclick: () => doSync() }, icon('refresh', 13), 'Sync');
  const pinBtn = h('button.btn.ghost.sm.ar-pin', {
    title: 'Pin sidebar open',
    onclick: () => {
      pinned = !pinned;
      pinBtn.classList.toggle('on', pinned);
      pinBtn.textContent = pinned ? 'Pinned' : 'Pin';
      if (pinned) setOpen(true);
    },
  }, 'Pin');
  const closeBtn = h('button.btn.ghost.sm.icon', { title: 'Close sidebar', onclick: () => { pinned = false; pinBtn.classList.remove('on'); pinBtn.textContent = 'Pin'; setOpen(false, true); } }, icon('x', 14));

  const cloudDot = h('span.ar-cloud-dot');
  const cloudText = h('span', null, 'Checking cloud archive…');
  const cloudBar = h('div.ar-cloud', null, cloudDot, cloudText);

  const searchIn = h('input.ar-search', {
    placeholder: 'Search Code, Research, Talk, Work…',
    oninput: (e) => { filter = e.target.value; paint(); },
  });
  const body = h('div.ar-body');

  const drawer = h('aside.ar-drawer', {
    'aria-label': 'Sabha workspace explorer',
    onmouseenter: () => cancelClose(),
    onmouseleave: () => scheduleClose(),
  },
  h('div.ar-head', null,
    h('span.ar-title', null, 'Sabha Explorer'),
    h('div.ar-head-acts', null, syncBtn, pinBtn, closeBtn)),
  cloudBar,
  h('div.ar-search-wrap', null, searchIn),
  body);

  function cancelClose() {
    if (closeTimer) { clearTimeout(closeTimer); closeTimer = 0; }
  }
  function scheduleClose() {
    if (pinned) return;
    cancelClose();
    closeTimer = setTimeout(() => { closeTimer = 0; setOpen(false); }, 260);
  }
  function setOpen(next, force = false) {
    cancelClose();
    if (!next && pinned && !force) return;
    open = !!next;
    drawer.classList.toggle('open', open);
    scrim.classList.toggle('open', open);
    if (open) refresh();
    window.dispatchEvent(new CustomEvent('sabha-archive-toggle', { detail: { open } }));
  }
  function hoverOpen() {
    cancelClose();
    if (!open) setOpen(true);
  }
  function toggle() { setOpen(!open, true); }

  async function refresh() {
    try {
      data = await get('/api/archive');
    } catch {
      const [cx, dk, lb, dr] = await Promise.all([
        get('/api/codex').catch(() => ({ jobs: [], cloud: {} })),
        get('/api/desk').catch(() => ({ jobs: [] })),
        get('/api/library').catch(() => ({ reports: [] })),
        get('/api/drive').catch(() => ({ files: [], sync: {} })),
      ]);
      data = {
        codex: cx.jobs || [],
        desk: dk.jobs || [],
        research: lb.reports || [],
        drive: (dr.files || []).filter((f) => /\.(pdf|ipynb|py|js|ts|md)$/i.test(f.name || '')).slice(0, 30),
        cloud: cx.cloud || dr.sync || {},
      };
    }
    paint();
  }

  async function doSync() {
    if (syncing) return;
    syncing = true;
    syncBtn.disabled = true;
    try {
      try {
        data = await post('/api/archive/sync');
      } catch {
        await post('/api/drive/sync').catch(() => {});
        await refresh();
      }
      paint();
    } finally {
      syncing = false;
      syncBtn.disabled = false;
    }
  }

  function finishTap() {
    if (!pinned) setOpen(false);
  }

  function paint() {
    const st = getState();
    const threads = Object.values(st.threads || {}).sort((a, b) => (b.updated_ts || b.created_ts || 0) - (a.updated_ts || a.created_ts || 0));
    const missions = Object.values(st.missions || {}).sort((a, b) => (b.created_ts || 0) - (a.created_ts || 0));
    const councils = Object.values(st.councils || {}).sort((a, b) => (b.created_ts || 0) - (a.created_ts || 0));
    const models = Object.values(st.models || {});

    const cl = data.cloud || {};
    cloudDot.classList.toggle('on', !!(cl.linked || cl.repo));
    cloudText.textContent = cl.repo
      ? `HF Cloud · ${cl.repo}`
      : cl.has_token
        ? 'HF Cloud ready · tap Sync'
        : 'Local box (add HF_TOKEN for cloud memory)';

    const total = (data.codex || []).length + (data.web_research || []).length + (data.research || []).length + (data.desk || []).length + threads.length + missions.length + councils.length;
    if (onCount) onCount(total);

    const q = filter.trim().toLowerCase();
    const hit = (s) => !q || String(s || '').toLowerCase().includes(q);
    clear(body);

    function makeGroup(key, label, ic, hue, modeTarget, count, buildKids) {
      const isOpen = !!q || expanded.has(key);
      const kids = isOpen ? buildKids() : [];
      if (q && !kids.length && !hit(label)) return null;
      const goBtn = h('span.ar-group-go', {
        title: `Open ${label}`,
        onclick: (e) => { e.stopPropagation(); nav.go(modeTarget); finishTap(); },
      }, 'open →');
      const hd = h('button.ar-group-hd', {
        onclick: () => {
          if (expanded.has(key)) expanded.delete(key); else expanded.add(key);
          paint();
        },
      },
      h('span.ar-group-tri', null, isOpen ? '▾' : '▸'),
      h('span.ar-group-ico', { style: { '--g-h': hue } }, icon(ic, 14)),
      h('span.ar-group-name', null, label),
      h('span.ar-group-cnt', null, String(count)),
      goBtn);
      return h('div.ar-group', null, hd, isOpen ? h('div.ar-group-kids', null, kids.length ? kids : h('div.ar-empty', null, `No ${label.toLowerCase()} items yet.`)) : null);
    }

    // 1) CODE (Codex artifacts + 1-tap Drive PDFs)
    const cxItems = (data.codex || []).filter((j) => hit(`${j.title} ${j.id} ${j.status}`));
    const drItems = (data.drive || []).filter((f) => hit(f.name));
    const gCode = makeGroup('codex', 'Code', 'braces', 'var(--sky)', 'codex', cxItems.length, () => {
      const els = [];
      for (const j of cxItems) {
        const c = j.counts || {};
        const isRun = j.status === 'running' || j.status === 'queued';
        const cloudOnly = j.in_cloud && !j.on_box;
        const badge = isRun ? h('span.ar-badge.live', null, 'live')
          : cloudOnly ? h('span.ar-badge.cloud', null, 'cloud · 1-tap')
          : j.in_cloud ? h('span.ar-badge.cloud', null, 'synced')
          : h('span.ar-badge', null, 'box');
        const dotCls = isRun ? 'running' : j.status === 'done' ? 'done' : j.status === 'failed' ? 'failed' : 'paused';
        els.push(h('button.ar-item', {
          onclick: () => { nav.openCodex(j.id); finishTap(); },
        },
        h('div.ar-item-top', null,
          h('span', { class: 'cx-dot ' + dotCls }),
          h('span.ar-item-name', { title: j.title }, j.title || j.id),
          badge),
        h('div.ar-item-meta', null, `${c.lines_done || 0}/${c.lines_total || 0} LOC · ${c.blocks || 0} blk · ${c.multiblocks || 0} MB · ${c.relations || 0} rel`)));
      }
      for (const f of drItems.slice(0, 6)) {
        els.push(h('button.ar-item', {
          onclick: async () => {
            try {
              const job = await post('/api/codex', { drive_file: f.name, title: f.name });
              nav.openCodex(job.id);
              finishTap();
            } catch (e) {
              alert('Could not dissect Drive file: ' + (e.message || e));
            }
          },
        },
        h('div.ar-item-top', null,
          icon('file', 12),
          h('span.ar-item-name', { title: f.name }, f.name),
          h('span.ar-badge.cloud', null, 'dissect')),
        h('div.ar-item-meta', null, `Drive · ${((f.size || 0) / (1024 * 1024)).toFixed(2)} MB`)));
      }
      return els;
    });

    // 2) WEB SCOUT (Saved Deep Web Searches & Price Scouts)
    const wrItems = (data.web_research || []).filter((w) => hit(`${w.query} ${w.mode} ${w.id} ${w.summary}`));
    const gScout = makeGroup('web_research', 'Web Scout', 'search', 'var(--mint)', 'ira', wrItems.length, () =>
      wrItems.slice(0, 14).map((w) => {
        const cloudOnly = w.in_cloud && w.on_box === false;
        const badge = cloudOnly ? h('span.ar-badge.cloud', null, 'cloud · 1-tap')
          : w.in_cloud ? h('span.ar-badge.cloud', null, 'saved')
          : h('span.ar-badge', null, w.mode || 'box');
        const st = w.stats || {};
        const priceNote = w.top_offer ? `${w.top_offer.price_raw || w.top_offer.price} @ ${w.top_offer.merchant || ''}` : `${st.pages_read || 0} pages · ${st.urls_scanned || 0} URLs`;
        return h('button.ar-item', {
          onclick: () => { nav.openWebScout ? nav.openWebScout(w.id) : nav.go('ira'); finishTap(); },
        },
        h('div.ar-item-top', null,
          h('span.ar-item-name', { title: w.query }, w.query || w.id),
          badge),
        h('div.ar-item-meta', null, priceNote));
      }));

    // 3) RESEARCH (Library reports local + GitHub)
    const rItems = (data.research || []).filter((r) => hit(`${r.title} ${r.question} ${r.lid}`));
    const gResearch = makeGroup('research', 'Research', 'flask', 'var(--lilac)', 'research', rItems.length, () =>
      rItems.slice(0, 12).map((r) => h('button.ar-item', {
        onclick: () => { nav.go('research'); finishTap(); },
      },
      h('div.ar-item-top', null,
        h('span.ar-item-name', { title: r.title }, r.title || r.lid),
        h('span.ar-badge' + (r.in_github ? '.cloud' : ''), null, r.in_github ? 'github' : 'box')),
      h('div.ar-item-meta', null, `${r.papers || 0} papers · ${r.waves || 0} waves`))));

    // 3) DESK (Data analysis jobs)
    const dItems = (data.desk || []).filter((d) => hit(`${d.goal} ${d.id} ${d.status}`));
    const gDesk = makeGroup('desk', 'Desk', 'desk', 'var(--mint)', 'desk', dItems.length, () =>
      dItems.slice(0, 10).map((d) => h('button.ar-item', {
        onclick: () => { nav.go('desk'); finishTap(); },
      },
      h('div.ar-item-top', null,
        h('span.ar-item-name', { title: d.goal }, d.goal || d.id),
        h('span.ar-badge' + (d.status === 'running' ? '.live' : ''), null, d.status || '')),
      h('div.ar-item-meta', null, `${(d.counts && d.counts.findings) || 0} findings · ${(d.counts && d.counts.done) || 0} tasks`))));

    // 4) TALK (Threads)
    const tItems = threads.filter((t) => hit(`${t.title} ${t.id}`));
    const gTalk = makeGroup('talk', 'Talk', 'chat', 'var(--sky)', 'talk', tItems.length, () =>
      tItems.slice(0, 10).map((t) => {
        const ag = st.agents[t.agent_id];
        return h('button.ar-item', {
          onclick: () => { nav.openThread ? nav.openThread(t.id) : nav.go('talk'); finishTap(); },
        },
        h('div.ar-item-top', null,
          h('span.ar-item-name', { title: t.title }, t.title || 'Conversation'),
          ag ? h('span.ar-badge', null, ag.name) : null),
        h('div.ar-item-meta', null, `${t.message_count || 0} messages`));
      }));

    // 5) WORK (Crew Missions)
    const mItems = missions.filter((m) => hit(`${m.title} ${m.prompt} ${m.status}`));
    const gWork = makeGroup('work', 'Work', 'board', 'var(--sun)', 'work', mItems.length, () =>
      mItems.slice(0, 10).map((m) => h('button.ar-item', {
        onclick: () => { nav.openMission(m.id); finishTap(); },
      },
      h('div.ar-item-top', null,
        h('span.ar-item-name', { title: m.title || m.prompt }, m.title || m.prompt || m.id),
        h('span.ar-badge' + (m.status === 'running' ? '.live' : ''), null, m.status || '')),
      h('div.ar-item-meta', null, `${(m.stats && m.stats.steps) || 0} steps · ${(m.stats && m.stats.tool_calls) || 0} tools`))));

    // 6) STUDY / PAPERS (Saved & analyzed research papers)
    const stItems = (data.studies || []).filter((s) => hit(`${s.title} ${s.id} ${s.status}`));
    const coItems = councils.filter((c) => hit(`${c.title} ${c.arxiv_id} ${c.status}`));
    const gCouncil = makeGroup('council', 'Papers & Study', 'crew', 'var(--rose)', 'council', stItems.length + coItems.length, () => [
      ...stItems.slice(0, 14).map((s) => {
        const cloudOnly = s.in_cloud && s.on_box === false;
        const badge = cloudOnly ? h('span.ar-badge.cloud', null, 'cloud · 1-tap')
          : s.in_cloud ? h('span.ar-badge.cloud', null, 'saved')
          : h('span.ar-badge', null, s.status || 'box');
        return h('button.ar-item', {
          onclick: () => { location.hash = `#/council/${encodeURIComponent(s.id)}`; nav.go('council'); finishTap(); },
        },
        h('div.ar-item-top', null,
          h('span.ar-item-name', { title: s.title }, s.title || s.id),
          badge),
        h('div.ar-item-meta', null, 'Study · Atlas / Vernier / Lantern / Horizon'));
      }),
      ...coItems.slice(0, 6).map((c) => h('button.ar-item', {
        onclick: () => { nav.go('council'); finishTap(); },
      },
      h('div.ar-item-top', null,
        h('span.ar-item-name', { title: c.title }, c.title || c.arxiv_id || c.id),
        h('span.ar-badge' + (c.status === 'running' ? '.live' : ''), null, c.status || '')),
      h('div.ar-item-meta', null, c.arxiv_id || 'council session'))),
    ]);

    // 7) WATCH & NIRMANA (Quick jump + active model summary)
    const gLive = makeGroup('live', 'Watch & Nirmana', 'orbit', 'var(--mint)', 'watch', models.length, () => [
      h('button.ar-item', { onclick: () => { nav.go('watch'); finishTap(); } },
        h('div.ar-item-top', null, icon('orbit', 12), h('span.ar-item-name', null, 'Live Orbit & Transcript'), h('span.ar-badge.live', null, 'watch')),
        h('div.ar-item-meta', null, 'All running agents across Sabha')),
      ...models.map((m) => h('button.ar-item', { onclick: () => { nav.go('nirmana'); finishTap(); } },
        h('div.ar-item-top', null, icon('loom', 12), h('span.ar-item-name', null, m.name || m.served_name), h('span.ar-badge', null, 'model')),
        h('div.ar-item-meta', null, `${m.context_window ? Math.round(m.context_window / 1024) + 'K ctx' : ''}`))),
    ]);

    for (const g of [gCode, gScout, gResearch, gDesk, gTalk, gCouncil, gLive]) {
      if (g) body.appendChild(g);
    }
  }

  subscribe('reset', () => refresh());
  subscribe('codex', () => refresh());
  subscribe('missions', () => { if (open) paint(); });
  subscribe('threads', () => { if (open) paint(); });
  subscribe('councils', () => { if (open) paint(); });

  return { drawer, scrim, toggle, hoverOpen, scheduleClose, setOpen, refresh, isOpen: () => open };
}
