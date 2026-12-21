// Themes: Noir (dark) + 5 eye-comfortable light reading themes (Soft Daylight, Warm Paper, Sepia, Sage, E-Ink).
// Choice is kept per browser. index.html sets data-theme & data-scheme before the first paint (no flash);
// this module keeps them in sync and tells canvas views (orbit, timeline, SeeEverything) via 'sabha-theme'.
import { clearColorCache } from './format.js';

const KEY = 'sabha.theme';
const dark = matchMedia('(prefers-color-scheme: dark)');

export const THEMES = [
  { id: 'dark',  name: 'Noir',          hint: 'Pure black · night',       scheme: 'dark',  bg: '#000000', card: '#0E0E11', ink: '#F5F5F7', accent: '#8B5CFF' },
  { id: 'light', name: 'Soft Daylight', hint: 'Warm off-white · zero glare', scheme: 'light', bg: '#F8F7F4', card: '#FDFCFA', ink: '#18181B', accent: '#3B82F6' },
  { id: 'paper', name: 'Warm Paper',    hint: 'Editorial cream · AAA',      scheme: 'light', bg: '#F9F6F0', card: '#FFFDF9', ink: '#2C323B', accent: '#2D5F7D' },
  { id: 'sepia', name: 'Sepia',         hint: 'Vintage book · low blue',    scheme: 'light', bg: '#F4ECD8', card: '#FAF6EB', ink: '#382F2D', accent: '#9C512C' },
  { id: 'sage',  name: 'Botanical Sage', hint: 'Calm green · long focus',   scheme: 'light', bg: '#EEF3EF', card: '#F8FBF9', ink: '#1F3026', accent: '#2F6B48' },
  { id: 'eink',  name: 'E-Ink',         hint: 'Kindle matte · crisp',       scheme: 'light', bg: '#ECEAE4', card: '#F6F5F0', ink: '#1A1A1A', accent: '#2B4C7E' },
];
const THEME_MAP = Object.fromEntries(THEMES.map((t) => [t.id, t]));

export function currentTheme() {
  const t = document.documentElement.dataset.theme;
  return THEME_MAP[t] ? t : 'dark';
}

export function isLightTheme(t = currentTheme()) {
  return t !== 'dark';
}

export function themeMeta(t = currentTheme()) {
  return THEME_MAP[t] || THEME_MAP.dark;
}

function sync() {
  const t = currentTheme();
  const info = themeMeta(t);
  document.documentElement.dataset.theme = t;
  document.documentElement.dataset.scheme = info.scheme;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', info.bg);
  clearColorCache();
  dispatchEvent(new CustomEvent('sabha-theme', { detail: t }));
}

export function initTheme() {
  sync();
  dark.addEventListener('change', () => {
    let chosen = null;
    try { chosen = localStorage.getItem(KEY); } catch { /* ignore */ }
    if (!chosen) { delete document.documentElement.dataset.theme; sync(); }
  });
}

export function setTheme(t) {
  const valid = THEME_MAP[t] ? t : 'dark';
  try { localStorage.setItem(KEY, valid); } catch { /* private window: the choice lasts this page */ }
  document.documentElement.dataset.theme = valid;
  sync();
}

export function toggleTheme() { setTheme(currentTheme() === 'dark' ? 'sepia' : 'dark'); }
