// Smooth gliding caret ("cursor smooth jump") for text inputs & textareas.
// Uses an isolated `contain: strict` offscreen mirror for multi-line textareas (exact browser
// wrapping & line-height, zero page reflow) and Canvas measurement for single-line inputs,
// always refreshing live bounding rects on rAF so CSS open transitions, floating-window drags,
// and auto-growing textareas never drift or protrude outside an input's border.

const SKIP_TYPES = new Set([
  'button', 'checkbox', 'color', 'date', 'datetime-local', 'file', 'hidden',
  'image', 'month', 'number', 'password', 'radio', 'range', 'reset', 'submit',
  'time', 'week',
]);

const MIRROR_PROPS = [
  'boxSizing', 'fontFamily', 'fontSize', 'fontStyle', 'fontVariant', 'fontWeight',
  'letterSpacing', 'lineHeight', 'paddingTop', 'paddingRight', 'paddingBottom',
  'paddingLeft', 'borderTopWidth', 'borderRightWidth', 'borderBottomWidth',
  'borderLeftWidth', 'textIndent', 'textTransform', 'wordSpacing', 'tabSize',
  'overflowWrap', 'wordBreak', 'whiteSpace', 'direction',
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

  const mcanvas = document.createElement('canvas');
  const mctx = mcanvas.getContext('2d');
  if (!mctx) return;

  // Isolated mirror element (`contain: strict`) so measuring textarea wrapping never reflows the page.
  const mirror = document.createElement('div');
  mirror.setAttribute('aria-hidden', 'true');
  mirror.style.cssText = [
    'position:fixed',
    'top:-99999px',
    'left:-99999px',
    'visibility:hidden',
    'pointer-events:none',
    'contain:strict',
    'overflow:hidden',
    'white-space:pre-wrap',
    'overflow-wrap:break-word',
  ].join(';');
  const mirrorBefore = document.createTextNode('');
  const mirrorMarker = document.createElement('span');
  mirrorMarker.textContent = '\u200b';
  mirror.append(mirrorBefore, mirrorMarker);
  document.body.appendChild(mirror);

  let activeEl = null;
  let styleCache = null; // cached computed typography per focused element
  let mirrorSig = '';
  let composing = false;
  let blinkTimer = 0;
  let settleTimer = 0;
  let raf = 0;
  let visible = false;
  let pendingTyping = false;
  let pendingInstant = false;

  const ro = typeof ResizeObserver !== 'undefined'
    ? new ResizeObserver(() => {
      if (activeEl && document.activeElement === activeEl) {
        mirrorSig = '';
        schedule(true, false);
      }
    })
    : null;

  function hideCaret(restoreNative = true) {
    if (visible) {
      caret.classList.remove('show', 'typing');
      visible = false;
    }
    if (restoreNative && activeEl) {
      activeEl.classList.remove('sb-sc-active');
    }
  }

  function readStyle(el) {
    const cs = getComputedStyle(el);
    const bl = parseFloat(cs.borderLeftWidth) || 0;
    const br = parseFloat(cs.borderRightWidth) || 0;
    const bt = parseFloat(cs.borderTopWidth) || 0;
    const bb = parseFloat(cs.borderBottomWidth) || 0;
    const pl = parseFloat(cs.paddingLeft) || 0;
    const pr = parseFloat(cs.paddingRight) || 0;
    const pt = parseFloat(cs.paddingTop) || 0;
    const pb = parseFloat(cs.paddingBottom) || 0;
    const fs = parseFloat(cs.fontSize) || 14;
    const rawLh = parseFloat(cs.lineHeight);
    const lh = Number.isFinite(rawLh) ? rawLh : Math.round(fs * 1.25);
    const caretH = Math.max(12, Math.round(Math.min(lh, fs * 1.32)));
    const font = `${cs.fontStyle || 'normal'} ${cs.fontWeight || '400'} ${cs.fontSize || '14px'} ${cs.fontFamily || 'sans-serif'}`;
    const ls = parseFloat(cs.letterSpacing) || 0;
    const ta = (cs.textAlign || 'left').toLowerCase();
    return {
      isInput: el.tagName === 'INPUT',
      cs,
      bl, br, bt, bb, pl, pr, pt, pb,
      fs, lh, caretH, font, ls, ta,
      warm: el.classList.contains('cx-idea-ta') || el.classList.contains('sf-ta'),
    };
  }

  function syncMirrorStyle(el, st) {
    // Match the exact inner content+padding box width (respecting vertical scrollbars)
    const boxW = el.clientWidth + st.bl + st.br;
    const sig = `${boxW}|${st.font}|${st.lh}|${st.pl}|${st.pr}|${st.pt}|${st.pb}`;
    if (sig === mirrorSig) return;
    mirrorSig = sig;
    const cs = st.cs;
    for (const prop of MIRROR_PROPS) {
      mirror.style[prop] = cs[prop];
    }
    mirror.style.boxSizing = 'border-box';
    mirror.style.width = `${boxW}px`;
    mirror.style.height = 'auto';
    mirror.style.minHeight = '0';
    mirror.style.maxHeight = 'none';
    mirror.style.whiteSpace = 'pre-wrap';
    mirror.style.overflowWrap = 'break-word';
  }

  function widthOf(str, ls) {
    if (!str) return 0;
    const w = mctx.measureText(str).width;
    return ls ? w + Math.max(0, str.length - 1) * ls : w;
  }

  function measureTextareaXY(el, st, rect, before) {
    syncMirrorStyle(el, st);
    // Keep huge documents bounded without drifting short/medium inputs
    mirrorBefore.nodeValue = before.length > 8000 ? before.slice(-8000) : before;
    const mr = mirror.getBoundingClientRect();
    const kr = mirrorMarker.getBoundingClientRect();
    const relX = kr.left - mr.left;
    const relY = kr.top - mr.top;
    const markerH = kr.height > 4 ? kr.height : st.lh;
    const ch = Math.max(12, Math.min(st.caretH, Math.round(markerH)));
    return {
      x: rect.left + relX - el.scrollLeft,
      y: rect.top + relY + (markerH - ch) / 2 - el.scrollTop,
      caretH: ch,
    };
  }

  function paintNow(instant, typing) {
    if (!activeEl || composing || !document.contains(activeEl) || document.activeElement !== activeEl) {
      hideCaret(true);
      return;
    }
    if (activeEl.selectionStart !== activeEl.selectionEnd) {
      hideCaret(true);
      return;
    }
    const rect = activeEl.getBoundingClientRect();
    if (rect.width <= 4 || rect.height <= 4) {
      hideCaret(true);
      return;
    }
    if (!styleCache) styleCache = readStyle(activeEl);
    const st = styleCache;

    // Visible interior box inside the element's borders (caret must NEVER poke past this)
    const minX = rect.left + st.bl + 2;
    const maxX = rect.left + st.bl + activeEl.clientWidth - 2;
    const minY = rect.top + st.bt + 1;
    const maxY = rect.top + st.bt + activeEl.clientHeight - 1;
    const availH = maxY - minY;
    if (availH < 8 || maxX <= minX) {
      hideCaret(true);
      return;
    }

    const pos = activeEl.selectionEnd ?? 0;
    const before = activeEl.value.slice(0, pos);
    let x, y, caretH = Math.min(st.caretH, Math.max(10, Math.floor(availH - 2)));

    if (st.isInput) {
      mctx.font = st.font;
      const textW = widthOf(before, st.ls);
      const innerLeft = rect.left + st.bl + st.pl;
      const innerW = Math.max(1, activeEl.clientWidth - st.pl - st.pr);
      if (st.ta === 'center') {
        const fullW = widthOf(activeEl.value, st.ls);
        x = innerLeft + Math.max(0, (innerW - fullW) / 2) + textW - activeEl.scrollLeft;
      } else if (st.ta === 'right') {
        const fullW = widthOf(activeEl.value, st.ls);
        x = innerLeft + Math.max(0, innerW - fullW) + textW - activeEl.scrollLeft;
      } else {
        x = innerLeft + textW - activeEl.scrollLeft;
      }
      // Single-line <input>: browsers always vertically center the line inside the padding box
      y = minY + (availH - caretH) / 2;
    } else {
      const pt = measureTextareaXY(activeEl, st, rect, before);
      x = pt.x;
      y = pt.y;
      caretH = Math.min(pt.caretH, Math.max(10, Math.floor(availH - 2)));
    }

    // If the caret's vertical midpoint is outside the visible scrolled area, hide cleanly
    const midY = y + caretH * 0.5;
    if (x < minX - 4 || x > maxX + 4 || midY < minY || midY > maxY) {
      hideCaret(false);
      return;
    }

    // Strictly clamp inside the element's inner border so the bar NEVER sticks out top/bottom/sides
    x = Math.max(minX, Math.min(maxX - 2, x));
    y = Math.max(minY + 1, Math.min(maxY - caretH - 1, y));

    if (!visible) activeEl.classList.add('sb-sc-active');
    caret.classList.toggle('warm', st.warm);
    caret.style.height = `${caretH}px`;
    if (instant || !visible) {
      caret.classList.add('instant');
      caret.style.transform = `translate3d(${x.toFixed(1)}px, ${y.toFixed(1)}px, 0)`;
      caret.classList.add('show');
      visible = true;
      requestAnimationFrame(() => caret.classList.remove('instant'));
    } else {
      caret.style.transform = `translate3d(${x.toFixed(1)}px, ${y.toFixed(1)}px, 0)`;
    }

    if (typing) {
      caret.classList.add('typing');
      clearTimeout(blinkTimer);
      blinkTimer = setTimeout(() => caret.classList.remove('typing'), 420);
    }
  }

  function schedule(instant = false, typing = false) {
    if (instant) pendingInstant = true;
    if (typing) pendingTyping = true;
    if (raf) return;
    raf = requestAnimationFrame(() => {
      raf = 0;
      const inst = pendingInstant, typ = pendingTyping;
      pendingInstant = false;
      pendingTyping = false;
      paintNow(inst, typ);
    });
  }

  document.addEventListener('focusin', (e) => {
    const el = e.target;
    if (!isTextEditable(el)) {
      if (activeEl) {
        if (ro) ro.unobserve(activeEl);
        hideCaret(true);
        activeEl = null;
        styleCache = null;
      }
      return;
    }
    if (activeEl && activeEl !== el) {
      if (ro) ro.unobserve(activeEl);
      activeEl.classList.remove('sb-sc-active');
    }
    activeEl = el;
    styleCache = readStyle(el);
    mirrorSig = '';
    if (ro) ro.observe(el);
    schedule(true, true);
    // Re-anchor once after any modal/popover open transition completes
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => {
      if (activeEl === el && document.activeElement === el) {
        styleCache = readStyle(el);
        mirrorSig = '';
        schedule(true, false);
      }
    }, 220);
  }, true);

  document.addEventListener('focusout', (e) => {
    if (e.target === activeEl) {
      clearTimeout(settleTimer);
      if (ro) ro.unobserve(activeEl);
      hideCaret(true);
      activeEl = null;
      styleCache = null;
      mirrorSig = '';
    }
  }, true);

  document.addEventListener('input', (e) => {
    if (e.target === activeEl) schedule(false, true);
  }, true);

  const NAV_KEYS = new Set(['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End', 'PageUp', 'PageDown']);
  document.addEventListener('keydown', (e) => {
    if (e.target === activeEl && NAV_KEYS.has(e.key)) schedule(false, true);
  }, true);

  document.addEventListener('pointerup', (e) => {
    if (activeEl && (e.target === activeEl || e.target === document.body)) {
      schedule(false, true);
    }
  }, true);

  document.addEventListener('selectionchange', () => {
    if (activeEl && document.activeElement === activeEl) schedule(false, true);
  });

  document.addEventListener('compositionstart', () => {
    composing = true;
    hideCaret(true);
  }, true);

  document.addEventListener('compositionend', () => {
    composing = false;
    if (activeEl) schedule(true, true);
  }, true);

  document.addEventListener('scroll', (e) => {
    if (!activeEl) return;
    if (e.target === activeEl) {
      schedule(true, false);
    } else if (document.activeElement === activeEl) {
      paintNow(true, false);
    }
  }, true);

  // Re-anchor if floating window moves or viewport resizes
  document.addEventListener('transitionend', () => {
    if (activeEl && document.activeElement === activeEl) schedule(true, false);
  }, true);

  window.addEventListener('resize', () => {
    if (activeEl && document.activeElement === activeEl) {
      styleCache = readStyle(activeEl);
      mirrorSig = '';
      paintNow(true, false);
    }
  }, { passive: true });
}
