// Smooth gliding caret ("cursor smooth jump") for all text inputs & textareas in Sabha.
// Uses an off-screen mirror element + GPU-composited translate3d(x, y, 0) overlay so typing,
// word jumps (Ctrl+Arrow), Home/End, and click jumps glide smoothly at 60/120fps with zero
// layout thrashing. Automatically yields to native caret during text selection, IME composition,
// non-text inputs, or prefers-reduced-motion.

const SKIP_TYPES = new Set(['button', 'checkbox', 'color', 'date', 'datetime-local', 'file', 'hidden', 'image', 'month', 'number', 'password', 'radio', 'range', 'reset', 'submit', 'time', 'week']);

const MIRROR_PROPS = [
  'direction', 'boxSizing', 'width', 'overflowX', 'overflowY',
  'borderTopWidth', 'borderRightWidth', 'borderBottomWidth', 'borderLeftWidth',
  'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft',
  'fontStyle', 'fontVariant', 'fontWeight', 'fontStretch', 'fontSize',
  'fontSizeAdjust', 'lineHeight', 'fontFamily', 'textAlign', 'textTransform',
  'textIndent', 'textDecoration', 'letterSpacing', 'wordSpacing', 'tabSize',
  'MozTabSize', 'whiteSpace', 'wordBreak', 'overflowWrap', 'wordWrap',
];

function isTextEditable(el) {
  if (!el || el.readOnly || el.disabled) return false;
  if (el.tagName === 'TEXTAREA') return true;
  if (el.tagName === 'INPUT') {
    const t = (el.type || 'text').toLowerCase();
    return !SKIP_TYPES.has(t);
  }
  return false;
}

export function initSmoothCaret() {
  if (typeof window === 'undefined' || !document.body) return;
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;

  const caret = document.createElement('div');
  caret.className = 'sb-smooth-caret';
  caret.setAttribute('aria-hidden', 'true');
  document.body.appendChild(caret);

  const mirror = document.createElement('div');
  mirror.className = 'sb-caret-mirror';
  mirror.setAttribute('aria-hidden', 'true');
  document.body.appendChild(mirror);

  let activeEl = null;
  let composing = false;
  let blinkTimer = 0;
  let raf = 0;
  let lastStyleKey = '';
  let visible = false;

  function hideCaret(restoreNative = true) {
    if (visible) {
      caret.classList.remove('show', 'typing');
      visible = false;
    }
    if (restoreNative && activeEl) {
      activeEl.classList.remove('sb-sc-active');
    }
  }

  function syncMirrorStyle(el) {
    const cs = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    const key = `${el.tagName}|${rect.width.toFixed(1)}|${cs.font}|${cs.padding}|${cs.letterSpacing}|${cs.lineHeight}`;
    if (key === lastStyleKey) return cs;
    lastStyleKey = key;
    const ms = mirror.style;
    for (const p of MIRROR_PROPS) ms[p] = cs[p];
    ms.width = rect.width + 'px';
    if (el.tagName === 'INPUT') {
      ms.whiteSpace = 'pre';
      ms.overflowWrap = 'normal';
      ms.wordBreak = 'normal';
    } else {
      ms.whiteSpace = 'pre-wrap';
      ms.overflowWrap = 'break-word';
    }
    return cs;
  }

  function measureCaret(el) {
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const cs = syncMirrorStyle(el);
    const pos = el.selectionEnd ?? 0;
    const before = el.value.slice(0, pos);
    mirror.textContent = before;
    const span = document.createElement('span');
    // Zero-width space ensures non-zero height even on empty lines / trailing newlines
    span.textContent = el.value.slice(pos, pos + 1) || '\u200b';
    mirror.appendChild(span);

    const mRect = mirror.getBoundingClientRect();
    const sRect = span.getBoundingClientRect();

    let x = rect.left + (sRect.left - mRect.left) - el.scrollLeft;
    let y = rect.top + (sRect.top - mRect.top) - el.scrollTop;
    const fs = parseFloat(cs.fontSize) || 14;
    const lh = parseFloat(cs.lineHeight);
    let h = Number.isFinite(lh) ? Math.min(lh, fs * 1.45) : fs * 1.28;
    // Vertically center inside single-line inputs
    if (el.tagName === 'INPUT') {
      const padT = parseFloat(cs.paddingTop) || 0;
      const padB = parseFloat(cs.paddingBottom) || 0;
      const innerH = rect.height - padT - padB;
      if (innerH > h) y = rect.top + padT + (innerH - h) / 2;
    } else {
      const spanH = sRect.height || h;
      if (spanH > h) y += (spanH - h) / 2;
    }

    const padL = parseFloat(cs.borderLeftWidth) || 0;
    const padR = parseFloat(cs.borderRightWidth) || 0;
    const padT = parseFloat(cs.borderTopWidth) || 0;
    const padB = parseFloat(cs.borderBottomWidth) || 0;

    // Hide if caret scrolled outside the visible box of the input/textarea
    if (x < rect.left + padL - 2 || x > rect.right - padR + 2 || y + h < rect.top + padT || y > rect.bottom - padB) {
      return null;
    }
    x = Math.max(rect.left + padL + 1, Math.min(rect.right - padR - 3, x));
    return { x, y, h };
  }

  function update({ instant = false, typing = false } = {}) {
    if (!activeEl || composing || !document.contains(activeEl)) {
      hideCaret(true);
      return;
    }
    // During range selection, yield cleanly to native selection
    if (activeEl.selectionStart !== activeEl.selectionEnd) {
      hideCaret(true);
      return;
    }
    const m = measureCaret(activeEl);
    if (!m) {
      hideCaret(false);
      return;
    }
    activeEl.classList.add('sb-sc-active');
    const isWarm = activeEl.classList.contains('cx-idea-ta') || activeEl.classList.contains('sf-ta');
    caret.classList.toggle('warm', isWarm);
    if (instant || !visible) {
      caret.classList.add('instant');
    } else {
      caret.classList.remove('instant');
    }
    caret.style.transform = `translate3d(${m.x.toFixed(1)}px, ${m.y.toFixed(1)}px, 0)`;
    caret.style.height = `${Math.max(13, Math.round(m.h))}px`;
    if (instant || !visible) {
      // Force layout commit so the next move smoothly glides from here
      void caret.offsetWidth;
      caret.classList.remove('instant');
    }
    caret.classList.add('show');
    visible = true;
    if (typing) {
      caret.classList.add('typing');
      clearTimeout(blinkTimer);
      blinkTimer = setTimeout(() => caret.classList.remove('typing'), 460);
    }
  }

  function scheduleUpdate(opts = {}) {
    if (raf) cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      raf = 0;
      update(opts);
    });
  }

  document.addEventListener('focusin', (e) => {
    const el = e.target;
    if (!isTextEditable(el)) {
      if (activeEl) { hideCaret(true); activeEl = null; }
      return;
    }
    if (activeEl && activeEl !== el) activeEl.classList.remove('sb-sc-active');
    activeEl = el;
    lastStyleKey = '';
    scheduleUpdate({ instant: true, typing: true });
  }, true);

  document.addEventListener('focusout', (e) => {
    if (e.target === activeEl) {
      hideCaret(true);
      activeEl = null;
      lastStyleKey = '';
    }
  }, true);

  document.addEventListener('input', (e) => {
    if (e.target === activeEl) scheduleUpdate({ typing: true });
  }, true);

  document.addEventListener('keydown', (e) => {
    if (e.target === activeEl) scheduleUpdate({ typing: true });
  }, true);

  document.addEventListener('keyup', (e) => {
    if (e.target === activeEl) scheduleUpdate({ typing: true });
  }, true);

  document.addEventListener('pointerdown', (e) => {
    if (e.target === activeEl) scheduleUpdate({ typing: true });
  }, true);

  document.addEventListener('pointerup', (e) => {
    if (e.target === activeEl) scheduleUpdate({ typing: true });
  }, true);

  document.addEventListener('selectionchange', () => {
    if (activeEl && document.activeElement === activeEl) scheduleUpdate({ typing: false });
  });

  document.addEventListener('compositionstart', () => {
    composing = true;
    hideCaret(true);
  }, true);

  document.addEventListener('compositionend', () => {
    composing = false;
    if (activeEl) scheduleUpdate({ instant: true, typing: true });
  }, true);

  // Keep caret locked to the input during any container or window scroll (instant, no lag)
  document.addEventListener('scroll', () => {
    if (activeEl && visible) update({ instant: true });
  }, true);

  window.addEventListener('resize', () => {
    if (activeEl && visible) { lastStyleKey = ''; update({ instant: true }); }
  }, { passive: true });
}
