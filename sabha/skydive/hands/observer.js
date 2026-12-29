(() => {
  if (window.__skydive) return;

  const INTERACTIVE_ROLES = new Set([
    "button",
    "link",
    "checkbox",
    "radio",
    "tab",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "option",
    "switch",
    "combobox",
    "textbox",
    "searchbox",
    "spinbutton",
    "slider",
  ]);

  const SEMANTIC_TAGS = new Set(["BUTTON", "INPUT", "SELECT", "TEXTAREA", "SUMMARY"]);

  // Per-document state: integer id -> WeakRef(Element), plus reverse lookup for last observe.
  const idToRef = new Map();
  let elemToId = new WeakMap();
  let nextId = 1;

  // Closure reference to our own overlay host node (plain <div> with closed shadow root).
  let cursorHost = null;
  let typingTargetRef = null;

  function isCursorHost(node) {
    return Boolean(cursorHost && node === cursorHost);
  }

  // Mutation counter incremented once per MutationObserver batch across document, open shadow roots,
  // and same-origin iframes.
  let mutations = 0;
  const observedRoots = new WeakSet();

  function attachMutationObserver(root) {
    if (!root || observedRoots.has(root)) return;
    observedRoots.add(root);
    try {
      const mo = new MutationObserver((records) => {
        for (const r of records) {
          if (isCursorHost(r.target)) continue;
          if (r.type === "childList") {
            const added = Array.from(r.addedNodes || []);
            const removed = Array.from(r.removedNodes || []);
            if (
              (added.length > 0 || removed.length > 0) &&
              added.every(isCursorHost) &&
              removed.every(isCursorHost)
            ) {
              continue;
            }
          }
          mutations += 1;
          break;
        }
      });
      mo.observe(root, {
        subtree: true,
        childList: true,
        attributes: true,
        characterData: true,
      });
    } catch (_err) {
      // Ignore inaccessible or detached roots.
    }
  }

  attachMutationObserver(document);

  function cleanText(s, maxLen = 80) {
    if (!s) return "";
    const collapsed = String(s).replace(/\s+/g, " ").trim();
    return collapsed.length > maxLen ? collapsed.slice(0, maxLen) : collapsed;
  }

  function getStyle(el) {
    const win = el && el.ownerDocument && el.ownerDocument.defaultView;
    if (!win) return null;
    try {
      return win.getComputedStyle(el);
    } catch (_err) {
      return null;
    }
  }

  function frameChainOffset(doc) {
    let ox = 0;
    let oy = 0;
    let curDoc = doc;
    for (let depth = 0; depth < 16; depth++) {
      if (!curDoc || curDoc === document) break;
      const win = curDoc.defaultView;
      if (!win) break;
      let frameEl = null;
      try {
        frameEl = win.frameElement;
      } catch (_err) {
        break;
      }
      if (!frameEl) break;
      const rect = frameEl.getBoundingClientRect();
      const cs = getStyle(frameEl);
      const bl = cs ? parseFloat(cs.borderLeftWidth) || 0 : 0;
      const bt = cs ? parseFloat(cs.borderTopWidth) || 0 : 0;
      const pl = cs ? parseFloat(cs.paddingLeft) || 0 : 0;
      const pt = cs ? parseFloat(cs.paddingTop) || 0 : 0;
      ox += rect.left + bl + pl;
      oy += rect.top + bt + pt;
      curDoc = frameEl.ownerDocument;
    }
    return [ox, oy];
  }

  function getTopBox(el) {
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) return null;
    const [ox, oy] = frameChainOffset(el.ownerDocument);
    return [
      Math.round(rect.left + ox),
      Math.round(rect.top + oy),
      Math.round(rect.width),
      Math.round(rect.height),
    ];
  }

  function isDeepActive(el) {
    let doc = document;
    let active = null;
    for (let depth = 0; depth < 16; depth++) {
      try {
        active = doc.activeElement;
      } catch (_err) {
        return false;
      }
      while (active && active.shadowRoot && active.shadowRoot.activeElement) {
        active = active.shadowRoot.activeElement;
      }
      if (active === el) return true;
      if (active && (active.tagName === "IFRAME" || active.tagName === "FRAME")) {
        try {
          if (active.contentDocument) {
            doc = active.contentDocument;
            continue;
          }
        } catch (_err) {
          return false;
        }
      }
      break;
    }
    return active === el;
  }

  function getDeepActiveElement() {
    let doc = document;
    let active = null;
    for (let depth = 0; depth < 16; depth++) {
      try {
        active = doc.activeElement;
      } catch (_err) {
        return null;
      }
      while (active && active.shadowRoot && active.shadowRoot.activeElement) {
        active = active.shadowRoot.activeElement;
      }
      if (active && (active.tagName === "IFRAME" || active.tagName === "FRAME")) {
        try {
          if (active.contentDocument) {
            doc = active.contentDocument;
            continue;
          }
        } catch (_err) {
          break;
        }
      }
      break;
    }
    return active;
  }

  function parentCrossingShadow(el) {
    if (!el) return null;
    if (el.parentElement) return el.parentElement;
    const root = el.getRootNode && el.getRootNode();
    if (root && root.host) return root.host;
    return null;
  }

  function isSemanticInteractive(el) {
    if (!el || el.nodeType !== 1) return false;
    const tag = el.tagName;
    if (tag === "INPUT") {
      return (el.type || "").toLowerCase() !== "hidden";
    }
    if (SEMANTIC_TAGS.has(tag)) return true;
    if (tag === "A") {
      return el.hasAttribute("href") || el.hasAttribute("onclick") || el.hasAttribute("tabindex");
    }
    if (tag === "LABEL") {
      return Boolean(el.control);
    }
    const roleAttr = (el.getAttribute("role") || "").trim().toLowerCase().split(/\s+/)[0];
    if (roleAttr && INTERACTIVE_ROLES.has(roleAttr)) return true;
    if (el.hasAttribute("contenteditable") && el.isContentEditable) {
      const parent = parentCrossingShadow(el);
      if (!parent || !parent.isContentEditable) return true;
    }
    if (el.hasAttribute("onclick") || typeof el.onclick === "function") return true;
    if (el.hasAttribute("tabindex")) {
      const ti = parseInt(el.getAttribute("tabindex"), 10);
      if (!Number.isNaN(ti) && ti >= 0) return true;
    }
    return false;
  }

  function hasInteractiveAncestor(el) {
    let cur = parentCrossingShadow(el);
    while (cur) {
      if (isSemanticInteractive(cur)) return true;
      cur = parentCrossingShadow(cur);
    }
    return false;
  }

  function isCursorPointerInteractive(el, cs) {
    if (!cs || cs.cursor !== "pointer") return false;
    const tag = el.tagName;
    if (tag === "HTML" || tag === "BODY" || tag === "MAIN" || tag === "SECTION" || tag === "FORM") {
      return false;
    }
    if (hasInteractiveAncestor(el)) return false;
    // Skip inherited cursor:pointer when immediate parent already has cursor:pointer and wraps text.
    const parent = parentCrossingShadow(el);
    if (parent && parent.tagName !== "BODY" && parent.tagName !== "HTML") {
      const pcs = getStyle(parent);
      if (pcs && pcs.cursor === "pointer") {
        // Only keep the inner element if it is itself a distinct small clickable leaf while parent is a big container.
        const pr = parent.getBoundingClientRect();
        const vw = window.innerWidth || 1280;
        const vh = window.innerHeight || 800;
        if (pr.width < vw * 0.85 && pr.height < vh * 0.85) return false;
      }
    }
    const txt = cleanText(el.innerText || el.textContent || "");
    if (!txt) return false;
    // Do not tag huge containers as clickable buttons.
    const rect = el.getBoundingClientRect();
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 800;
    if (rect.width >= vw * 0.9 && rect.height >= vh * 0.9) return false;
    return true;
  }

  function getRole(el) {
    const explicit = (el.getAttribute("role") || "").trim().toLowerCase().split(/\s+/)[0];
    if (explicit) return explicit;
    const tag = el.tagName;
    if (tag === "A") return el.hasAttribute("href") ? "link" : "a";
    if (tag === "BUTTON" || tag === "SUMMARY") return "button";
    if (tag === "TEXTAREA") return "textbox";
    if (tag === "SELECT") return el.multiple || el.size > 1 ? "listbox" : "combobox";
    if (tag === "LABEL") return "label";
    if (tag === "INPUT") {
      const t = (el.type || "text").toLowerCase();
      if (t === "button" || t === "submit" || t === "reset" || t === "image") return "button";
      if (t === "checkbox") return "checkbox";
      if (t === "radio") return "radio";
      if (t === "range") return "slider";
      if (t === "search") return "searchbox";
      if (t === "number") return "spinbutton";
      return "textbox";
    }
    if (el.isContentEditable) return "textbox";
    return tag.toLowerCase();
  }

  function getAccessibleName(el) {
    // 1. aria-label
    const ariaLabel = cleanText(el.getAttribute("aria-label"));
    if (ariaLabel) return ariaLabel;

    // 2. aria-labelledby (resolved inside the same root node)
    const labelledBy = (el.getAttribute("aria-labelledby") || "").trim();
    if (labelledBy) {
      const root = el.getRootNode ? el.getRootNode() : el.ownerDocument;
      const parts = [];
      for (const refId of labelledBy.split(/\s+/)) {
        const target =
          (root && typeof root.getElementById === "function" && root.getElementById(refId)) ||
          (el.ownerDocument && el.ownerDocument.getElementById(refId));
        if (target) {
          const t = cleanText(target.innerText || target.textContent);
          if (t) parts.push(t);
        }
      }
      if (parts.length) return cleanText(parts.join(" "));
    }

    // 3. label[for] or wrapping <label>
    const tag = el.tagName;
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") {
      if (el.labels && el.labels.length > 0) {
        const parts = [];
        for (const lbl of el.labels) {
          const cloneText = labelTextWithoutControl(lbl);
          if (cloneText) parts.push(cloneText);
        }
        if (parts.length) return cleanText(parts.join(" "));
      }
      if (el.id) {
        const root = el.getRootNode ? el.getRootNode() : el.ownerDocument;
        if (root && typeof root.querySelector === "function") {
          try {
            const lbl = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
            if (lbl) {
              const t = labelTextWithoutControl(lbl);
              if (t) return t;
            }
          } catch (_err) {
            // Ignore selector errors.
          }
        }
      }
    }

    // 4. innerText (not for select/input/textarea whose textContent is option list or value)
    if (tag !== "INPUT" && tag !== "SELECT" && tag !== "TEXTAREA") {
      const txt = cleanText(el.innerText || el.textContent);
      if (txt) return txt;
    }

    // 5. placeholder
    const placeholder = cleanText(el.getAttribute("placeholder"));
    if (placeholder) return placeholder;

    // 6. title
    const title = cleanText(el.getAttribute("title"));
    if (title) return title;

    // 7. alt (on element or nested img)
    const alt = cleanText(el.getAttribute("alt"));
    if (alt) return alt;
    if (el.querySelector) {
      const img = el.querySelector("img[alt]");
      if (img) {
        const imgAlt = cleanText(img.getAttribute("alt"));
        if (imgAlt) return imgAlt;
      }
    }

    // 8. value for button inputs
    if (tag === "INPUT") {
      const t = (el.type || "").toLowerCase();
      if (t === "button" || t === "submit" || t === "reset") {
        const v = cleanText(el.value);
        if (v) return v;
      }
    }

    return "";
  }

  function labelTextWithoutControl(lbl) {
    const pieces = [];
    for (const node of lbl.childNodes) {
      if (node.nodeType === 3) {
        pieces.push(node.nodeValue || "");
      } else if (node.nodeType === 1) {
        const t = node.tagName;
        if (t !== "INPUT" && t !== "SELECT" && t !== "TEXTAREA" && t !== "BUTTON") {
          pieces.push(node.innerText || node.textContent || "");
        }
      }
    }
    return cleanText(pieces.join(" "));
  }

  function getValue(el) {
    const tag = el.tagName;
    if (tag === "INPUT") {
      const t = (el.type || "text").toLowerCase();
      if (t === "password") {
        return el.value ? "•••" : "";
      }
      if (t === "checkbox" || t === "radio" || t === "button" || t === "submit" || t === "reset") {
        return "";
      }
      return cleanText(el.value || "", 200);
    }
    if (tag === "TEXTAREA") {
      return cleanText(el.value || "", 200);
    }
    if (tag === "SELECT") {
      const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
      return opt ? cleanText(opt.textContent || opt.value || "", 200) : "";
    }
    if (el.isContentEditable) {
      return cleanText(el.innerText || el.textContent || "", 200);
    }
    return "";
  }

  function getState(el) {
    const state = [];
    if (el.disabled === true || el.getAttribute("aria-disabled") === "true") {
      state.push("disabled");
    }
    if (el.checked === true || el.getAttribute("aria-checked") === "true") {
      state.push("checked");
    }
    if (isDeepActive(el)) {
      state.push("focused");
    }
    const expanded = el.getAttribute("aria-expanded");
    if (
      expanded === "true" ||
      (el.tagName === "SUMMARY" && el.parentElement && el.parentElement.open === true)
    ) {
      state.push("expanded");
    }
    if (el.selected === true || el.getAttribute("aria-selected") === "true") {
      state.push("selected");
    }
    return state;
  }

  function getFormSubmitText(el) {
    if (!el || el.nodeType !== 1) return null;
    const form = el.form || (typeof el.closest === "function" ? el.closest("form") : null);
    if (!form) return null;
    const candidates = form.querySelectorAll(
      'button[type="submit"], button:not([type]), input[type="submit"]'
    );
    for (const btn of candidates) {
      const cs = getStyle(btn);
      if (cs && cs.display === "none") continue;
      const name = getAccessibleName(btn) || cleanText(btn.value || "");
      if (name) return name;
    }
    return null;
  }

  function isInComposer(el) {
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur.tagName === "TEXTAREA") return true;
      if (cur.isContentEditable) return true;
      const role = (cur.getAttribute("role") || "").toLowerCase();
      if (role === "textbox" && cur.getAttribute("aria-multiline") === "true") return true;
      cur = parentCrossingShadow(cur);
    }
    return false;
  }

  function buildDescription(el, id, box, includeMeta = false) {
    const tag = el.tagName.toLowerCase();
    const type = tag === "input" ? (el.type || "text").toLowerCase() : "";
    let href = "";
    if (tag === "a" || tag === "area") {
      const rawHref = el.href || el.getAttribute("href") || "";
      href = String(rawHref).slice(0, 200);
    }
    const desc = {
      id: id ?? null,
      role: getRole(el),
      name: getAccessibleName(el),
      tag,
      box: box || getTopBox(el) || [0, 0, 0, 0],
      value: getValue(el),
      type,
      href,
      state: getState(el),
    };
    if (includeMeta) {
      desc.form_submit_text = getFormSubmitText(el);
      desc.in_composer = isInComposer(el);
      desc.autocomplete = (el.getAttribute("autocomplete") || "").toLowerCase();
      desc.is_password = tag === "input" && type === "password";
      desc.aria_label = cleanText(el.getAttribute("aria-label") || "");
      desc.text = tag !== "input" && tag !== "select" && tag !== "textarea"
        ? cleanText(el.innerText || el.textContent || "")
        : "";
      desc.interactive = isSemanticInteractive(el) || isCursorPointerInteractive(el, getStyle(el));
    }
    return desc;
  }

  function isVisibleElement(el, cs) {
    if (!el || !el.isConnected) return false;
    if (!cs) return false;
    if (cs.display === "none") return false;
    if (cs.visibility === "hidden" || cs.visibility === "collapse") return false;
    if (parseFloat(cs.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width >= 1 && rect.height >= 1;
  }

  function observe(maxElems = 150) {
    const vw = Math.round(window.innerWidth) || 1280;
    const vh = Math.round(window.innerHeight) || 800;
    const collected = [];
    let crossOriginFrames = 0;
    let domOrder = 0;

    function walkRoot(root, ox, oy, clipLeft, clipTop, clipRight, clipBottom) {
      if (!root) return;
      attachMutationObserver(root);

      const children = root.children || root.childNodes || [];
      for (const node of children) {
        if (node.nodeType !== 1) continue;
        const el = node;
        if (isCursorHost(el)) continue;
        const cs = getStyle(el);
        if (!cs || cs.display === "none" || parseFloat(cs.opacity) === 0) {
          continue;
        }

        const tag = el.tagName;

        // Recurse into same-origin iframes (and count cross-origin ones).
        if (tag === "IFRAME" || tag === "FRAME") {
          const fRect = el.getBoundingClientRect();
          if (fRect.width >= 1 && fRect.height >= 1) {
            const bl = parseFloat(cs.borderLeftWidth) || 0;
            const bt = parseFloat(cs.borderTopWidth) || 0;
            const pl = parseFloat(cs.paddingLeft) || 0;
            const pt = parseFloat(cs.paddingTop) || 0;
            const fLeft = ox + fRect.left + bl + pl;
            const fTop = oy + fRect.top + bt + pt;
            const fRight = ox + fRect.right;
            const fBottom = oy + fRect.bottom;
            const cL = Math.max(clipLeft, fLeft);
            const cT = Math.max(clipTop, fTop);
            const cR = Math.min(clipRight, fRight);
            const cB = Math.min(clipBottom, fBottom);

            let childDoc = null;
            try {
              childDoc = el.contentDocument;
            } catch (_err) {
              crossOriginFrames += 1;
              continue;
            }
            if (!childDoc) {
              crossOriginFrames += 1;
              continue;
            }
            if (cR > cL && cB > cT && childDoc.documentElement) {
              attachMutationObserver(childDoc);
              walkRoot(childDoc.documentElement, fLeft, fTop, cL, cT, cR, cB);
            }
          }
          continue;
        }

        const visible = cs.visibility !== "hidden" && cs.visibility !== "collapse";
        if (visible && (isSemanticInteractive(el) || isCursorPointerInteractive(el, cs))) {
          const rect = el.getBoundingClientRect();
          if (rect.width >= 1 && rect.height >= 1) {
            const x = ox + rect.left;
            const y = oy + rect.top;
            const r = x + rect.width;
            const b = y + rect.height;
            if (r > clipLeft && b > clipTop && x < clipRight && y < clipBottom) {
              collected.push({
                el,
                box: [
                  Math.round(x),
                  Math.round(y),
                  Math.max(1, Math.round(rect.width)),
                  Math.max(1, Math.round(rect.height)),
                ],
                order: domOrder++,
              });
            }
          }
        }

        // Traverse open shadow root (used heavily by Colab, Kaggle, and web components).
        if (el.shadowRoot) {
          walkRoot(el.shadowRoot, ox, oy, clipLeft, clipTop, clipRight, clipBottom);
        }

        // Traverse light DOM children.
        if (el.children && el.children.length > 0) {
          walkRoot(el, ox, oy, clipLeft, clipTop, clipRight, clipBottom);
        }
      }
    }

    if (document.documentElement) {
      walkRoot(document.documentElement, 0, 0, 0, 0, vw, vh);
    }

    // Sort in reading order: top-to-bottom bands (8px tolerance), then left-to-right, then DOM order.
    collected.sort((a, b) => {
      const bandA = Math.floor(a.box[1] / 8);
      const bandB = Math.floor(b.box[1] / 8);
      if (bandA !== bandB) return bandA - bandB;
      if (a.box[0] !== b.box[0]) return a.box[0] - b.box[0];
      return a.order - b.order;
    });

    idToRef.clear();
    elemToId = new WeakMap();
    nextId = 1;

    const limit = Math.max(0, Number(maxElems) || 150);
    const elements = [];
    for (const item of collected) {
      if (elements.length >= limit) break;
      const id = nextId++;
      idToRef.set(id, new WeakRef(item.el));
      elemToId.set(item.el, id);
      elements.push(buildDescription(item.el, id, item.box, false));
    }

    const docEl = document.documentElement;
    const body = document.body;
    const docH = Math.round(
      Math.max(
        docEl ? docEl.scrollHeight : 0,
        body ? body.scrollHeight : 0,
        vh
      )
    );

    return {
      url: String(location.href || ""),
      title: String(document.title || ""),
      elements,
      viewport: {
        w: vw,
        h: vh,
        dpr: window.devicePixelRatio || 1,
        scroll_x: Math.round(window.scrollX || window.pageXOffset || 0),
        scroll_y: Math.round(window.scrollY || window.pageYOffset || 0),
        doc_h: docH,
      },
      frames: {
        cross_origin: crossOriginFrames,
      },
    };
  }

  function lookup(id) {
    const ref = idToRef.get(Number(id));
    if (!ref) return null;
    const el = ref.deref();
    if (!el || !el.isConnected) return null;
    return el;
  }

  function deepElementAt(x, y) {
    let doc = document;
    let cx = x;
    let cy = y;
    let el = null;

    for (let depth = 0; depth < 16; depth++) {
      let hit = null;
      try {
        hit = doc.elementFromPoint(cx, cy);
      } catch (_err) {
        return el;
      }
      if (!hit) return el;
      el = hit;

      // Pierce nested open shadow roots.
      while (el && el.shadowRoot && typeof el.shadowRoot.elementFromPoint === "function") {
        const inner = el.shadowRoot.elementFromPoint(cx, cy);
        if (!inner || inner === el) break;
        el = inner;
      }

      // Pierce same-origin iframes.
      if (el && (el.tagName === "IFRAME" || el.tagName === "FRAME")) {
        let childDoc = null;
        try {
          childDoc = el.contentDocument;
        } catch (_err) {
          break; // Cross-origin iframe: stop at the iframe element itself.
        }
        if (!childDoc) break;
        const rect = el.getBoundingClientRect();
        const cs = getStyle(el);
        const bl = cs ? parseFloat(cs.borderLeftWidth) || 0 : 0;
        const bt = cs ? parseFloat(cs.borderTopWidth) || 0 : 0;
        const pl = cs ? parseFloat(cs.paddingLeft) || 0 : 0;
        const pt = cs ? parseFloat(cs.paddingTop) || 0 : 0;
        cx = cx - rect.left - bl - pl;
        cy = cy - rect.top - bt - pt;
        doc = childDoc;
        continue;
      }
      break;
    }

    return el;
  }

  function nearestObservedOrInteractive(el) {
    let cur = el;
    let firstInteractive = null;
    while (cur && cur.nodeType === 1) {
      if (elemToId.has(cur)) return cur;
      if (!firstInteractive && (isSemanticInteractive(cur) || isCursorPointerInteractive(cur, getStyle(cur)))) {
        firstInteractive = cur;
      }
      cur = parentCrossingShadow(cur);
    }
    return firstInteractive || el;
  }

  function elementAt(x, y) {
    const raw = deepElementAt(x, y);
    if (!raw) return null;
    const target = nearestObservedOrInteractive(raw);
    const id = elemToId.has(target) ? elemToId.get(target) : null;
    return buildDescription(target, id, getTopBox(target), true);
  }

  function describe(id) {
    const el = lookup(id);
    if (!el) return null;
    const cs = getStyle(el);
    const desc = buildDescription(el, Number(id), getTopBox(el), true);
    desc.visible = isVisibleElement(el, cs);
    return desc;
  }

  function activeElement() {
    const el = getDeepActiveElement();
    if (!el || el.tagName === "BODY" || el.tagName === "HTML") return null;
    const id = elemToId.has(el) ? elemToId.get(el) : null;
    return buildDescription(el, id, getTopBox(el), true);
  }

  function scrollIntoViewIfNeeded(id) {
    const el = lookup(id);
    if (!el) return null;

    // If element lives inside a same-origin iframe, bring the iframe into view first.
    let curDoc = el.ownerDocument;
    const frames = [];
    for (let depth = 0; depth < 16; depth++) {
      if (!curDoc || curDoc === document) break;
      const win = curDoc.defaultView;
      if (!win) break;
      let frameEl = null;
      try {
        frameEl = win.frameElement;
      } catch (_err) {
        break;
      }
      if (!frameEl) break;
      frames.push(frameEl);
      curDoc = frameEl.ownerDocument;
    }
    for (let i = frames.length - 1; i >= 0; i--) {
      const fRect = frames[i].getBoundingClientRect();
      if (fRect.top < 0 || fRect.bottom > window.innerHeight || fRect.left < 0 || fRect.right > window.innerWidth) {
        frames[i].scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      }
    }

    const box = getTopBox(el);
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 800;
    if (box) {
      const cx = box[0] + box[2] / 2;
      const cy = box[1] + box[3] / 2;
      if (cx < 0 || cx > vw || cy < 0 || cy > vh) {
        el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      }
    } else {
      el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
    }
    return getTopBox(el);
  }

  function focus(id) {
    const el = lookup(id);
    if (!el) return false;
    try {
      if (el.ownerDocument && el.ownerDocument.defaultView) {
        el.ownerDocument.defaultView.focus();
      }
      el.focus({ preventScroll: true });
      return true;
    } catch (_err) {
      return false;
    }
  }

  function setSelect(id, optionText) {
    const el = lookup(id);
    if (!el) return { ok: false, error: "element not found" };
    if (el.tagName !== "SELECT") return { ok: false, error: `element <${el.tagName.toLowerCase()}> is not a <select>` };
    const want = String(optionText ?? "").trim();
    const wantLow = want.toLowerCase();
    const opts = Array.from(el.options || []);
    let matchIdx = opts.findIndex((o) => (o.textContent || "").trim() === want);
    if (matchIdx < 0) {
      matchIdx = opts.findIndex((o) => (o.textContent || "").trim().toLowerCase() === wantLow);
    }
    if (matchIdx < 0) {
      matchIdx = opts.findIndex((o) => (o.value || "").trim() === want);
    }
    if (matchIdx < 0) {
      const avail = opts.slice(0, 10).map((o) => (o.textContent || "").trim());
      return { ok: false, error: `option ${JSON.stringify(want)} not found (available: ${avail.join(", ")})` };
    }
    el.selectedIndex = matchIdx;
    opts[matchIdx].selected = true;
    const WinEvent = (el.ownerDocument && el.ownerDocument.defaultView && el.ownerDocument.defaultView.Event) || Event;
    el.dispatchEvent(new WinEvent("input", { bubbles: true, composed: true }));
    el.dispatchEvent(new WinEvent("change", { bubbles: true, composed: true }));
    return {
      ok: true,
      value: el.value,
      text: (opts[matchIdx].textContent || "").trim(),
    };
  }

  function readValue(id) {
    const el = id == null ? getDeepActiveElement() : lookup(id);
    if (!el) return null;
    const tag = el.tagName;
    if (tag === "INPUT") {
      const t = (el.type || "text").toLowerCase();
      if (t === "checkbox" || t === "radio" || t === "button" || t === "submit" || t === "reset") {
        return null;
      }
      return String(el.value ?? "");
    }
    if (tag === "TEXTAREA") return String(el.value ?? "");
    if (tag === "SELECT") {
      const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
      return opt ? (opt.textContent || "").trim() : String(el.value ?? "");
    }
    if (el.isContentEditable) return String(el.innerText ?? el.textContent ?? "");
    return null;
  }

  function hasText(needle) {
    if (!needle) return true;
    const want = String(needle);
    function searchRoot(root) {
      if (!root) return false;
      const text = root.innerText || root.textContent || "";
      if (text.includes(want)) return true;
      const all = root.querySelectorAll ? root.querySelectorAll("*") : [];
      for (const el of all) {
        if (el.shadowRoot && searchRoot(el.shadowRoot)) return true;
        if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
          try {
            if (el.contentDocument && el.contentDocument.body && searchRoot(el.contentDocument.body)) {
              return true;
            }
          } catch (_err) {
            // Ignore cross-origin iframes.
          }
        }
      }
      return false;
    }
    return searchRoot(document.body || document.documentElement);
  }

  function markTypingTarget() {
    const el = getDeepActiveElement();
    typingTargetRef = el ? new WeakRef(el) : null;
    return Boolean(el);
  }

  function typingTargetFocused() {
    if (!typingTargetRef) return false;
    const expected = typingTargetRef.deref();
    if (!expected || !expected.isConnected) return false;
    return getDeepActiveElement() === expected;
  }

  function mutationCount() {
    return mutations;
  }

  // ------------------------------------------------------------------ visible cursor overlay (window mode)

  let cursorWrap = null;
  let cursorPill = null;
  let cursorRipple = null;
  let cursorLastX = null;
  let cursorLastY = null;
  let cursorVisible = false;

  function ensureCursor() {
    try {
      const docEl = document.documentElement;
      if (!docEl) return false;
      if (cursorHost && cursorHost.isConnected && cursorWrap && cursorPill && cursorRipple) {
        return true;
      }
      const host = document.createElement("div");
      host.setAttribute("aria-hidden", "true");
      host.style.position = "fixed";
      host.style.top = "0";
      host.style.left = "0";
      host.style.width = "0";
      host.style.height = "0";
      host.style.overflow = "visible";
      host.style.pointerEvents = "none";
      host.style.zIndex = "2147483647";
      host.style.margin = "0";
      host.style.padding = "0";
      host.style.border = "0";
      host.style.display = "none";

      const shadow = host.attachShadow({ mode: "closed" });

      const wrap = document.createElement("div");
      wrap.style.position = "fixed";
      wrap.style.top = "0";
      wrap.style.left = "0";
      wrap.style.pointerEvents = "none";
      wrap.style.willChange = "transform";
      wrap.style.transform = "translate3d(0px, 0px, 0)";
      wrap.style.transition = "transform 80ms cubic-bezier(0.22, 1, 0.36, 1)";

      const svgNS = "http://www.w3.org/2000/svg";
      const svg = document.createElementNS(svgNS, "svg");
      svg.setAttribute("width", "22");
      svg.setAttribute("height", "22");
      svg.setAttribute("viewBox", "0 0 24 24");
      svg.style.display = "block";
      svg.style.filter = "drop-shadow(0 1px 2px rgba(0, 0, 0, 0.45))";
      svg.style.pointerEvents = "none";

      const path = document.createElementNS(svgNS, "path");
      path.setAttribute("d", "M2 2 L2 19 L7.5 14.2 L11.5 22 L14.5 20.5 L10.5 12.8 L17.5 12.8 Z");
      path.setAttribute("fill", "#2563eb");
      path.setAttribute("stroke", "#ffffff");
      path.setAttribute("stroke-width", "1.8");
      path.setAttribute("stroke-linejoin", "round");
      svg.appendChild(path);

      const pill = document.createElement("div");
      pill.style.position = "absolute";
      pill.style.left = "18px";
      pill.style.top = "14px";
      pill.style.padding = "2px 7px";
      pill.style.borderRadius = "999px";
      pill.style.background = "rgba(15, 23, 42, 0.9)";
      pill.style.color = "#f8fafc";
      pill.style.fontFamily = "system-ui, -apple-system, Segoe UI, Roboto, sans-serif";
      pill.style.fontSize = "11px";
      pill.style.fontWeight = "600";
      pill.style.lineHeight = "1.3";
      pill.style.whiteSpace = "nowrap";
      pill.style.boxShadow = "0 1px 4px rgba(0, 0, 0, 0.35)";
      pill.style.pointerEvents = "none";
      pill.style.display = "none";

      wrap.appendChild(svg);
      wrap.appendChild(pill);

      const ripple = document.createElement("div");
      ripple.style.position = "fixed";
      ripple.style.top = "0";
      ripple.style.left = "0";
      ripple.style.width = "28px";
      ripple.style.height = "28px";
      ripple.style.marginLeft = "-14px";
      ripple.style.marginTop = "-14px";
      ripple.style.borderRadius = "50%";
      ripple.style.border = "2px solid #3b82f6";
      ripple.style.background = "rgba(59, 130, 246, 0.25)";
      ripple.style.pointerEvents = "none";
      ripple.style.opacity = "0";
      ripple.style.transform = "translate3d(-100px, -100px, 0) scale(0.3)";

      shadow.appendChild(ripple);
      shadow.appendChild(wrap);
      cursorHost = host;
      try {
        docEl.appendChild(host);
      } catch (appendErr) {
        cursorHost = null;
        throw appendErr;
      }

      cursorWrap = wrap;
      cursorPill = pill;
      cursorRipple = ripple;
      cursorVisible = false;
      return true;
    } catch (_err) {
      return false;
    }
  }

  function cursorMove(x, y, label = "") {
    try {
      if (!ensureCursor()) return false;
      const nx = Number(x) || 0;
      const ny = Number(y) || 0;
      const text = label ? String(label) : "";
      cursorPill.textContent = text;
      cursorPill.style.display = text ? "inline-block" : "none";

      if (!cursorVisible) {
        const startX = cursorLastX != null ? cursorLastX : nx;
        const startY = cursorLastY != null ? cursorLastY : ny;
        cursorWrap.style.transition = "none";
        cursorWrap.style.transform = `translate3d(${startX}px, ${startY}px, 0)`;
        cursorHost.style.display = "block";
        void cursorWrap.offsetWidth;
      }
      cursorWrap.style.transition = "transform 80ms cubic-bezier(0.22, 1, 0.36, 1)";
      cursorWrap.style.transform = `translate3d(${nx}px, ${ny}px, 0)`;
      cursorLastX = nx;
      cursorLastY = ny;
      cursorVisible = true;
      return true;
    } catch (_err) {
      return false;
    }
  }

  function cursorClick(x, y) {
    try {
      if (!ensureCursor()) return false;
      const nx = Number(x) || 0;
      const ny = Number(y) || 0;
      if (!cursorVisible) {
        cursorHost.style.display = "block";
        cursorVisible = true;
      }
      cursorWrap.style.transform = `translate3d(${nx}px, ${ny}px, 0)`;
      cursorLastX = nx;
      cursorLastY = ny;

      if (typeof cursorRipple.animate === "function") {
        cursorRipple.animate(
          [
            { transform: `translate3d(${nx}px, ${ny}px, 0) scale(0.3)`, opacity: 0.9 },
            { transform: `translate3d(${nx}px, ${ny}px, 0) scale(1.8)`, opacity: 0 },
          ],
          { duration: 220, easing: "ease-out", fill: "forwards" }
        );
      } else {
        cursorRipple.style.transform = `translate3d(${nx}px, ${ny}px, 0) scale(1)`;
        cursorRipple.style.opacity = "0.7";
        setTimeout(() => {
          if (cursorRipple) cursorRipple.style.opacity = "0";
        }, 250);
      }
      return true;
    } catch (_err) {
      return false;
    }
  }

  function cursorHide() {
    try {
      if (cursorHost) {
        cursorHost.style.display = "none";
      }
      cursorVisible = false;
      return true;
    } catch (_err) {
      return false;
    }
  }

  window.__skydive = {
    observe,
    elementAt,
    describe,
    activeElement,
    scrollIntoViewIfNeeded,
    focus,
    setSelect,
    readValue,
    hasText,
    markTypingTarget,
    typingTargetFocused,
    mutationCount,
    cursor: {
      move: cursorMove,
      click: cursorClick,
      hide: cursorHide,
    },
  };
})();
