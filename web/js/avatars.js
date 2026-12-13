import { h } from './dom.js';

export const ROYAL_AVATARS = [
  { id: 'crown', label: 'Sovereign Halo' },
  { id: 'tiara', label: 'Lotus Prism' },
  { id: 'knight', label: 'Aegis Visor' },
  { id: 'owl', label: 'Oracle Noctis' },
  { id: 'wizard', label: 'Astral Weaver' },
  { id: 'tinker', label: 'Chrono Architect' },
  { id: 'compass', label: 'Nova Wayfinder' },
  { id: 'shield', label: 'Vanguard Crest' },
];

const BY_NAME = {
  lead: 'crown',
  scout: 'compass',
  critic: 'owl',
  builder: 'tinker',
  drafter: 'crown',
  judge: 'tiara',
  analyst: 'owl',
  challenger: 'knight',
};

export function avatarIdFor(agent) {
  if (!agent) return 'crown';
  if (agent.avatar && ROYAL_AVATARS.some((a) => a.id === agent.avatar)) return agent.avatar;
  const n = String(agent.name || '').trim().toLowerCase();
  if (BY_NAME[n]) return BY_NAME[n];
  const r = String(agent.role || '').trim().toLowerCase();
  if (BY_NAME[r]) return BY_NAME[r];
  let sum = 0;
  for (let i = 0; i < n.length; i++) sum += n.charCodeAt(i);
  return ROYAL_AVATARS[sum % ROYAL_AVATARS.length].id;
}

const palette = {
  crown: ['#fff2aa', '#ffac47'],
  tiara: ['#ffccf5', '#f464bc'],
  knight: ['#adeeff', '#498aff'],
  owl: ['#ffeb94', '#ff805d'],
  wizard: ['#f1caff', '#a16aff'],
  tinker: ['#a1ffe3', '#12d7ad'],
  compass: ['#c1ffff', '#26cffa'],
  shield: ['#cdceff', '#8375ff'],
};

const dark = '#101331';
const path = (d, fill, stroke, width = 1) =>
  h('path', { d, fill, stroke, 'stroke-width': width });
const dot = (cx, cy, r, fill, stroke, width = 1) =>
  h('circle', { cx, cy, r, fill, stroke, 'stroke-width': width });
const spark = (x, y, scale = 1) => h('g', { transform: `translate(${x} ${y}) scale(${scale})` },
  path('M0-4L1-1 4 0 1 1 0 4-1 1-4 0-1-1Z', 'white'));

function artwork(id, glass, light, accent) {
  const crystal = (d) => path(d, glass, light, .85);
  const line = (d, width = 1) => path(d, 'none', light, width);
  switch (id) {
    case 'crown':
      return [
        crystal('M4 10L11 15 16 6 21 15 28 10 24 22Q16 20 8 22Z'),
        path('M4 10L11 15 8 22ZM16 6V21L11 15ZM28 10L24 22 21 15Z', light),
        path('M11 15L16 21 21 15 16 17Z', dark),
        line('M7 24Q16 21 25 24', 1.8),
        path('M16 2L18 4 16 6 14 4ZM5 6L7 8 5 10 3 8ZM27 6L29 8 27 10 25 8Z', light),
        spark(16, 15, .78),
      ];
    case 'tiara':
      return [
        crystal('M16 25Q5 24 3 13Q12 13 16 25Q20 13 29 13Q27 24 16 25Z'),
        h('g', { opacity: .85 }, crystal('M16 24Q6 19 8 7Q16 10 16 24Q16 10 24 7Q26 19 16 24Z')),
        crystal('M16 3Q7 14 16 23Q25 14 16 3Z'),
        path('M16 5V21Q9 14 16 5Z', light),
        dot(16, 17, 4, dark, accent), spark(16, 17),
        line('M8 24L16 27 24 24', 1.5),
      ];
    case 'knight':
      return [
        crystal('M13 12L6 3 14 7 16 12 18 7 26 3 19 12Z'),
        crystal('M5 14L9 9 16 6 23 9 27 14 24 23 16 29 8 23Z'),
        path('M16 6L9 9 5 14 16 17ZM16 19L24 16 23 22 16 28Z', light),
        path('M5 12L16 16 27 12 24 19 19 20 16 28 13 20 8 19Z', dark),
        path('M7 15L16 17 25 15 22 18 16 19 10 18Z', '#89ffff'),
        line('M16 8V14M16 21V25', 1.5),
      ];
    case 'owl':
      return [
        crystal('M5 5L16 10 27 5 25 15 28 24 22 21 16 28 10 21 4 24 7 15Z'),
        path('M6 7L16 12 26 7 22 19 16 24 10 19Z', dark),
        line('M7 17L6 21 10 18M25 17L26 21 22 18M12 21L16 25 20 21'),
        [11, 21].map(x => [
          dot(x, 14, 4.6, dark, light, 1.45), dot(x, 14, 2.6, accent),
          dot(x, 14, 1.45, dark), dot(x + .7, 13, .75, 'white'),
        ]),
        path('M13.5 18L16 16 18.5 18 16 22Z', light),
      ];
    case 'wizard':
      return [
        crystal('M5 24L13 8 22 3 19 10 26 23 16 28Z'),
        path('M13 8L22 3 16 11 5 24Z', light),
        path('M10 23Q16 6 22 23L16 27Z', dark, accent),
        spark(16, 20, .85),
        line('M10 16C-10 30 27 23 29 14Q29 11 22 13', 1.6),
        spark(7, 10, .77), spark(25, 8, .63), dot(25, 19, 1.65, light),
      ];
    case 'tinker':
      return [
        ...[0, 60, 120].map(angle => h('g', { transform: `rotate(${angle} 16 16)` },
          h('ellipse', { cx: 16, cy: 16, rx: 6.8, ry: 13, stroke: glass, 'stroke-width': 1.65 }),
          dot(16, 3, 1.85, light, dark, .65))),
        crystal('M16 9L22 12.5V19.5L16 23 10 19.5V12.5Z'),
        path('M10 13L16 16 22 13V19L16 23 10 19Z', dark),
        dot(16, 16, 3.6, accent), dot(16, 16, 2.2, 'white'),
      ];
    case 'compass':
      return [
        dot(16, 16, 12.5, 'none', accent), dot(16, 16, 10.5, 'none', light, .65),
        ...[0, 90, 180, 270].map(angle => h('g', { transform: `rotate(${angle} 16 16)` },
          line('M13 3L13.5 5M19 3L18.5 5'),
          path('M16 13L8 8 13 16Z', accent),
          crystal('M16 2L19 13 16 16 13 13Z'), path('M16 2V16L13 13Z', light))),
        dot(16, 16, 3.2, dark, light), dot(16, 16, 1.45, 'white'),
      ];
    case 'shield':
      return [
        crystal('M16 3L28 8 25 21 16 29 7 21 4 8Z'),
        path('M16 3V29L7 21 4 8Z', light),
        path('M16 6L25 10 23 19 16 25 9 19 7 10Z', dark),
        path('M8 11L16 16 24 11 23 16 16 22 9 16Z', glass),
        line('M16 7V24M9 17L16 12 23 17M8 11L16 17 24 11'),
        spark(16, 15, 1.25),
      ];
  }
}

// SVG paint servers share a document-wide namespace, including across repeated messages.
let serial = 0;
export function kingBadge(agentOrId, size = 16) {
  const key = typeof agentOrId === 'string' ? agentOrId : avatarIdFor(agentOrId);
  const id = Object.hasOwn(palette, key) ? key : 'crown';
  const [light, accent] = palette[id];
  const uid = 'sba' + (++serial).toString(36);
  const stop = (offset, color, opacity = 1) =>
    h('stop', { offset, 'stop-color': color, 'stop-opacity': opacity });
  const defs = h('defs', null,
    h('linearGradient', { id: uid + 'p', x2: '85%', y2: '100%' },
      stop(0, 'white'), stop(.28, light), stop(.52, accent), stop(.76, 'currentColor'), stop(1, '#85faff')),
    h('radialGradient', { id: uid + 'g' },
      stop(0, light, .7), stop(.48, accent, .32), stop(1, 'currentColor', 0)));
  return h('span.king-badge', { 'aria-hidden': 'true' },
    h('svg', { width: size, height: size, viewBox: '0 0 32 32', fill: 'none',
      'stroke-linejoin': 'round', 'stroke-linecap': 'round' },
      defs, dot(16, 16, 16, `url(#${uid}g)`),
      h('g.badge-orbit', { opacity: .8 },
        h('circle', { cx: 16, cy: 16, r: 15, stroke: light, 'stroke-width': .8, 'stroke-dasharray': '24 4 2 7 5 5' }),
        spark(5.5, 26, .48), dot(27, 6, .9, 'white')),
      artwork(id, `url(#${uid}p)`, light, accent)));
}
