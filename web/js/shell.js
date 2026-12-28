// Top bar: wordmark + lotus mark, mode switch, session clock, GPU chips, mute, crew, connection dot.
import { h, icon, setText, clear } from './dom.js';
import { subscribe, getState, sessionWindow } from './store.js';
import { fmtDur, serverNow } from './format.js';
import { isMuted, setMuted } from './notify.js';
import { lotusGlyph } from './lotus.js';
import { iraAvatar } from './ira_avatar.js';
import { THEMES, currentTheme, themeMeta, setTheme } from './theme.js';
import { openProfile, initials } from './profile.js';
import { get } from './api.js';

// 9 powers: Code · Research · Desk · Watch · Talk · Council · Nirmana · Ira · Skydive
export const MODES = ['codex', 'research', 'desk', 'watch', 'talk', 'council', 'nirmana', 'ira', 'skydive'];
const LABEL = { codex: 'Code', research: 'Research', desk: 'Desk', watch: 'Watch', talk: 'Talk', council: 'Council', nirmana: 'Nirmana', ira: 'Ira', skydive: 'Skydive' };
const TAB_ICON = { codex: 'braces', research: 'flask', desk: 'desk', watch: 'orbit', talk: 'chat', council: 'crew', nirmana: 'loom', ira: 'sparkles', skydive: 'compass' };

function shortGpu(name) {
  const s = String(name || 'GPU').replace(/NVIDIA|Tesla|GeForce|Corporation/gi, '').trim();
  const m = s.match(/(A100|H100|H200|L4|T4|V100|P100|A10G?|L40S?|RTX\s?\w+|\w+)/i);
  return m ? m[1].replace(/\s+/g, '') : s.slice(0, 8);
}

export function createTopbar({ onMode, onCrew, onPalette, onArchive, onArchiveHover, onArchiveLeave, onLogo }) {
  // mode switch with sliding highlight
  const hl = h('span.seg-hl');
  const navIraAv = iraAvatar(18, 'idle');
  const mobIraAv = iraAvatar(21, 'idle');
  const navIraLbl = h('span', null, 'Ira');
  const mobIraLbl = h('span', null, 'Ira');
  addEventListener('sabha-ira-avatar', (e) => {
    const id = e.detail && e.detail.id;
    if (!id) return;
    navIraAv.setAvatar && navIraAv.setAvatar(id);
    mobIraAv.setAvatar && mobIraAv.setAvatar(id);
    const nm = id[0].toUpperCase() + id.slice(1);
    navIraLbl.textContent = nm;
    mobIraLbl.textContent = nm;
  });
  const btns = MODES.map((m, i) => h('button', { 'aria-pressed': 'false', title: `${LABEL[m]} (${i + 1})`, onclick: () => onMode(m) },
    m === 'ira' ? h('span.ira-tab-wrap', null, navIraAv, navIraLbl) : LABEL[m]));
  const seg = h('div.seg.mode-switch', { role: 'tablist', 'aria-label': 'Mode' }, hl, btns);
  // the same switch as a bottom tab bar: CSS shows it on phones and hides the segmented control there
  const tabs = MODES.map((m) => h('button.tab', { 'aria-pressed': 'false', 'aria-label': LABEL[m], onclick: () => onMode(m) },
    m === 'ira' ? mobIraAv : icon(TAB_ICON[m], 21, 1.6), m === 'ira' ? mobIraLbl : h('span', null, LABEL[m])));
  const tabbar = h('nav.tabbar', { 'aria-label': 'Mode' }, tabs);

  // session clock
  const C = 2 * Math.PI * 11;
  const arc = h('circle', { cx: 14, cy: 14, r: 11, class: 'clock-arc', 'stroke-dasharray': `${C} ${C}`, 'stroke-dashoffset': '0', transform: 'rotate(-90 14 14)' });
  const clockLabel = h('span.clock-label');
  const clock = h('div.session-clock', { title: 'Cloud session time left' },
    h('svg', { width: 28, height: 28, viewBox: '0 0 28 28', 'aria-hidden': 'true' },
      h('circle', { cx: 14, cy: 14, r: 11, class: 'clock-track' }), arc,
      h('circle', { cx: 14, cy: 14, r: 2, class: 'clock-pin' })),
    clockLabel);

  const gpus = h('div.gpus');
  const muteBtn = h('button.btn.ghost.icon.mute-btn', { onclick: () => setMuted(!isMuted()) });
  const themeMenu = h('div.theme-pop', { hidden: true, role: 'menu', 'aria-label': 'Choose theme' });
  let themeOpen = false;
  const closeThemeMenu = () => { themeOpen = false; themeMenu.hidden = true; themeBtn.setAttribute('aria-expanded', 'false'); };
  const themeBtn = h('button.btn.ghost.icon.theme-btn', {
    'aria-haspopup': 'menu',
    'aria-expanded': 'false',
    onclick: (e) => {
      e.stopPropagation();
      themeOpen = !themeOpen;
      themeMenu.hidden = !themeOpen;
      themeBtn.setAttribute('aria-expanded', String(themeOpen));
    },
  });
  const themeWrap = h('div.theme-wrap', null, themeBtn, themeMenu);
  const paintTheme = () => {
    const cur = currentTheme();
    const info = themeMeta(cur);
    const d = cur === 'dark';
    themeBtn.replaceChildren(icon(d ? 'sun' : 'moon', 17));
    themeBtn.title = `Theme: ${info.name} (click to pick eye-comfort modes)`;
    themeBtn.setAttribute('aria-label', themeBtn.title);
    clear(themeMenu);
    themeMenu.append(
      h('div.theme-pop-h', null, 'Appearance & Eye Comfort'),
      ...THEMES.map((t) => h('button', {
        class: 'theme-opt' + (t.id === cur ? ' on' : ''),
        role: 'menuitemradio',
        'aria-checked': String(t.id === cur),
        onclick: (e) => { e.stopPropagation(); setTheme(t.id); closeThemeMenu(); },
      },
      h('span.theme-swatch', { style: { background: t.bg, borderColor: t.accent } },
        h('i', { style: { background: t.ink } })),
      h('span.theme-opt-txt', null, h('b', null, t.name), h('small', null, t.hint)),
      t.id === cur ? h('span.theme-chk', null, icon('check', 13)) : null)));
  };
  document.addEventListener('click', (e) => { if (themeOpen && !themeWrap.contains(e.target)) closeThemeMenu(); });
  document.addEventListener('keydown', (e) => { if (themeOpen && e.key === 'Escape') closeThemeMenu(); });
  paintTheme();
  addEventListener('sabha-theme', paintTheme);
  const dot = h('span.conn-dot', { role: 'status' });
  // your profile: initials once you give a name, keys inside (profile.js)
  const meFace = h('span.me-face', null, icon('crew', 15));
  const paintMe = (st) => {
    const ini = initials(st && st.profile && st.profile.name);
    meFace.replaceChildren(ini ? document.createTextNode(ini) : icon('crew', 15));
    meBtn.classList.toggle('named', !!ini);
    meBtn.title = ini ? `${st.profile.name} · your profile and keys` : 'Your profile and keys';
  };
  const meBtn = h('button.me-btn', { title: 'Your profile and keys', 'aria-label': 'Your profile and keys', onclick: () => openProfile(paintMe) }, meFace);
  get('/api/settings').then(paintMe).catch(() => {});
  const demo = h('span.chip.mono.demo-chip', { hidden: true }, 'demo');
  // the count opens the sidebar of all past work; the name itself goes to Watch
  const arCount = h('span.wm-cnt', {
    hidden: true,
    title: 'Browse all your work',
    onclick: (e) => { e.preventDefault(); e.stopPropagation(); onArchive && onArchive(); },
  }, '0');
  const wordmark = h('a.wordmark.ar-trigger', {
    href: '#/watch',
    'aria-label': 'Sabha: go to Watch',
    title: 'Sabha: go to Watch (hover to browse all your work)',
    onmouseenter: () => onArchiveHover && onArchiveHover(),
    onmouseleave: () => onArchiveLeave && onArchiveLeave(),
    onclick: (e) => { e.preventDefault(); onLogo ? onLogo() : onArchive && onArchive(); },
  }, lotusGlyph(28), h('span.wm-text', null, 'Sabha'), arCount);
  addEventListener('sabha-archive-toggle', (e) => {
    wordmark.classList.toggle('open', !!(e.detail && e.detail.open));
  });

  const el = h('header.topbar', null,
    h('div.tb-left', null,
      wordmark,
      demo),
    h('div.tb-center', null, seg),
    h('div.tb-right', null,
      clock, gpus,
      h('button.btn.ghost.icon.palette-btn', { title: 'Command palette (Ctrl+K)', onclick: onPalette }, icon('search', 16)),
      themeWrap, muteBtn,
      h('button.btn.crew-btn', { onclick: onCrew }, icon('crew', 15), h('span', null, 'Crew')),
      meBtn, dot));

  function setMode(mode) {
    btns.forEach((b, i) => b.setAttribute('aria-pressed', String(MODES[i] === mode)));
    tabs.forEach((b, i) => b.setAttribute('aria-pressed', String(MODES[i] === mode)));
    requestAnimationFrame(() => {
      const b = btns[MODES.indexOf(mode)];
      if (!b) return;
      hl.style.left = b.offsetLeft + 'px';
      hl.style.width = b.offsetWidth + 'px';
    });
  }

  function renderClock() {
    const st = getState();
    const tel = st.telemetry;
    let left, limit;
    if (tel && Number.isFinite(tel.uptime_s) && tel.session_limit_s) {
      limit = tel.session_limit_s;
      left = limit - tel.uptime_s - (Date.now() / 1000 - st.telemetryAt);
    } else {
      const w = sessionWindow();
      limit = w.limit; left = w.end - serverNow();
    }
    left = Math.max(0, left);
    const frac = limit ? Math.max(0, Math.min(1, left / limit)) : 0;
    arc.setAttribute('stroke-dashoffset', String(C * (1 - frac)));
    clock.classList.toggle('low', left < 3600 && left >= 900);
    clock.classList.toggle('crit', left < 900);
    setText(clockLabel, left > 0 ? `${fmtDur(left)} left` : 'session over');
    clock.title = `Cloud session: ${fmtDur(limit - left)} used of ${fmtDur(limit)}`;
  }

  let lastTel = null, fleetInfo = null;
  function renderGpus(tel = lastTel) {
    lastTel = tel;
    clear(gpus);
    const list = (tel && tel.gpus) || [];
    for (const g of list.slice(0, 4)) {
      const memFrac = g.mem_total_mb ? g.mem_used_mb / g.mem_total_mb : 0;
      const util = Math.round(g.util || 0);
      gpus.appendChild(h('div', { class: 'gpu-chip' + (util > 5 ? ' busy' : ''), title: `${g.name} · ${util}% util · ${Math.round(g.mem_used_mb || 0)} / ${Math.round(g.mem_total_mb || 0)} MB${g.temp_c != null ? ' · ' + g.temp_c + '°C' : ''}` },
        h('span.gpu-name', null, shortGpu(g.name)),
        h('span.gpu-util', null, `${util}%`),
        h('span.gpu-mem', null, h('span', { style: { width: Math.round(memFrac * 100) + '%' } }))));
    }
    if (fleetInfo && fleetInfo.gpus_remote > 0) {
      const busy = fleetInfo.total_inflight > 0;
      gpus.appendChild(h('div', {
        class: 'gpu-chip' + (busy ? ' busy' : ''),
        title: `Team fleet: ${fleetInfo.gpus_total} GPUs across ${fleetInfo.boxes_up} boxes (${fleetInfo.total_inflight}/${fleetInfo.total_conc} slots active)`,
      }, h('span.gpu-name', null, `+${fleetInfo.gpus_remote} fleet`), h('span.gpu-util', null, `${fleetInfo.total_inflight}/${fleetInfo.total_conc}`)));
    } else if (!list.length && tel) {
      gpus.appendChild(h('div.gpu-chip.none', { title: 'No local GPU (coordinator or CPU box)' }, h('span.gpu-name', null, 'cpu'), h('span.gpu-util', null, `${Math.round(tel.cpu_pct || 0)}%`)));
    }
  }
  async function refreshFleet() {
    try { fleetInfo = await get('/api/fleet/status'); renderGpus(); } catch { /* older hub or unauth */ }
  }

  function renderMute() {
    clear(muteBtn);
    muteBtn.appendChild(icon(isMuted() ? 'bell-off' : 'bell', 16));
    muteBtn.title = isMuted() ? 'Chimes off' : 'Chimes on';
    muteBtn.setAttribute('aria-pressed', String(!isMuted()));
  }

  function renderConn(c) {
    dot.className = 'conn-dot ' + c;
    const t = { live: 'Live', connecting: 'Connecting', reconnecting: 'Reconnecting', auth: 'Needs a token', offline: 'Offline' }[c] || c;
    dot.title = t; dot.setAttribute('aria-label', t);
  }

  subscribe('telemetry', (tel) => { renderGpus(tel); renderClock(); });
  subscribe('box', () => refreshFleet());
  subscribe('reset', (st) => { demo.hidden = !(st.app && st.app.demo); renderClock(); refreshFleet(); });
  subscribe('conn', renderConn);
  subscribe('mute', renderMute);
  setInterval(renderClock, 15000);
  setInterval(() => { if (!document.hidden) refreshFleet(); }, 15000);
  addEventListener('resize', () => setMode(getState().ui.mode));
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => setMode(getState().ui.mode));
  renderMute(); renderConn(getState().conn); renderClock();
  return {
    el, tabbar, setMode,
    setArchiveCount(n) { arCount.textContent = String(n || 0); arCount.hidden = !n; },
  };
}
