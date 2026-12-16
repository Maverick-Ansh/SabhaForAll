// Reusable Sabha UI primitives: segmented switches, drag-and-drop file guards, and RAF-throttled streaming markdown.
import { h, icon } from './dom.js';
import { renderInto } from './md.js';

/** Build a compact segmented button group. options: [[value, label], ...] */
export function segmentedSwitch(options, current, onChange, ariaLabel = 'View mode') {
  return h('div.st-viewswitch', { role: 'group', 'aria-label': ariaLabel },
    options.map(([val, lbl]) => h('button', {
      class: 'st-vbtn' + (current === val ? ' on' : ''),
      type: 'button',
      'aria-pressed': String(current === val),
      onclick: () => onChange(val),
    }, lbl)));
}

/** Attach full-container drag-and-drop file handling with depth counter so child boundaries never flicker. */
export function wireFileDrop(container, overlay, dropTarget, onFile) {
  let depth = 0;
  const hasFiles = (e) => !!(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'));
  container.addEventListener('dragenter', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth++;
    overlay.hidden = false;
    if (dropTarget) dropTarget.classList.add('dragover');
  });
  container.addEventListener('dragover', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  container.addEventListener('dragleave', (e) => {
    if (!hasFiles(e)) return;
    depth = Math.max(0, depth - 1);
    if (depth === 0) {
      overlay.hidden = true;
      if (dropTarget) dropTarget.classList.remove('dragover');
    }
  });
  container.addEventListener('drop', (e) => {
    if (!e.dataTransfer || !e.dataTransfer.files || !e.dataTransfer.files.length) return;
    e.preventDefault();
    depth = 0;
    overlay.hidden = true;
    if (dropTarget) dropTarget.classList.remove('dragover');
    onFile(e.dataTransfer.files[0]);
  });
}

/** RAF-throttled live markdown streamer for token-by-token LLM output. */
export function createStreamView(cls = 'md st-md st-streaming') {
  const el = h('div', { class: cls });
  let text = '';
  let raf = 0;
  const paint = () => { raf = 0; renderInto(el, text); };
  return {
    el,
    append(delta) {
      if (!delta) return;
      text += delta;
      if (!raf) raf = requestAnimationFrame(paint);
    },
    finish(finalText) {
      if (raf) { cancelAnimationFrame(raf); raf = 0; }
      el.classList.remove('st-streaming');
      text = finalText != null ? finalText : text;
      renderInto(el, text);
    },
    get text() { return text; },
  };
}

/** Format byte sizes cleanly for upload chips. */
export function fmtBytes(n) {
  if (!n) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function dropOverlayCard(label) {
  return h('div.st-drop-overlay', { hidden: true },
    h('div.st-drop-overlay-card', null, icon('upload', 30), h('div', null, label)));
}
