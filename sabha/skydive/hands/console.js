(() => {
  "use strict";

  const TOKEN_HEADER = "X-Skydive-Console";
  let consoleToken = "";
  let currentState = null;
  let liveTimer = null;
  let liveObjectUrl = null;
  let launcherShotUrl = null;
  let settingsDirty = false;

  const $ = (id) => document.getElementById(id);

  function extractTokenFromHash() {
    const hash = window.location.hash || "";
    const match = hash.match(/(?:^#|&)t=([^&]+)/);
    if (match && match[1]) {
      consoleToken = decodeURIComponent(match[1]);
      // Drop token from the URL bar immediately.
      try {
        window.history.replaceState(null, "", window.location.pathname + window.location.search);
      } catch (_err) {
        // Ignore history restrictions.
      }
    }
  }

  function showError(msg) {
    const el = $("error-banner");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = String(msg);
    el.classList.remove("hidden");
  }

  async function apiFetch(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (consoleToken) {
      headers[TOKEN_HEADER] = consoleToken;
    }
    if (opts.json !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, {
      method: opts.method || "GET",
      headers,
      body: opts.json !== undefined ? JSON.stringify(opts.json) : opts.body,
      cache: "no-store",
    });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        if (j && j.error) detail = j.error;
      } catch (_err) {
        // Ignore parse error.
      }
      throw new Error(detail);
    }
    return resp;
  }

  async function apiJson(path, opts = {}) {
    const resp = await apiFetch(path, opts);
    return resp.json();
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeEl(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function renderConnection(conn) {
    if (!conn) return;
    $("st-watcher").textContent = conn.watcher_error
      ? `${conn.watcher} (${conn.watcher_error})`
      : String(conn.watcher || "—");
    $("st-link").textContent = conn.link_error
      ? `${conn.link} (${conn.link_error})`
      : String(conn.link || "—");
    const box = conn.box || {};
    const boxParts = [];
    if (box.url) boxParts.push(box.url);
    if (box.boot) boxParts.push(`boot:${box.boot.slice(0, 8)}`);
    $("st-box").textContent = boxParts.length ? boxParts.join(" ") : "none";
    $("st-model").textContent = String(conn.model || "unknown");
  }

  function renderApprovals(list) {
    const panel = $("approvals-panel");
    const container = $("approvals-list");
    clearNode(container);
    if (!list || list.length === 0) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    for (const ap of list) {
      const box = makeEl("div", "item-card item-warn");
      box.appendChild(makeEl("div", "item-title", `Approve action: ${ap.target || ap.action?.kind || "action"}`));
      box.appendChild(makeEl("div", "item-meta", `Reason: ${ap.reason || ""}`));
      box.appendChild(makeEl("div", "item-meta", `URL: ${ap.url || ""}`));
      box.appendChild(makeEl("div", "item-code", JSON.stringify(ap.action || {})));

      const actions = makeEl("div", "row");
      const btnOk = makeEl("button", "btn btn-ok", "Approve");
      btnOk.type = "button";
      btnOk.addEventListener("click", async () => {
        try {
          await apiJson(`/api/approvals/${encodeURIComponent(ap.id)}`, {
            method: "POST",
            json: { decision: "approve" },
          });
          showError("");
        } catch (err) {
          showError(err.message);
        }
      });
      const btnNo = makeEl("button", "btn btn-danger", "Deny");
      btnNo.type = "button";
      btnNo.addEventListener("click", async () => {
        try {
          await apiJson(`/api/approvals/${encodeURIComponent(ap.id)}`, {
            method: "POST",
            json: { decision: "deny" },
          });
          showError("");
        } catch (err) {
          showError(err.message);
        }
      });
      actions.appendChild(btnOk);
      actions.appendChild(btnNo);
      box.appendChild(actions);
      container.appendChild(box);
    }
  }

  function renderOffers(list) {
    const panel = $("offers-panel");
    const container = $("offers-list");
    clearNode(container);
    if (!list || list.length === 0) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    for (const off of list) {
      const box = makeEl("div", "item-card");
      box.appendChild(makeEl("div", "item-title", `Sabha UI task: ${off.text || ""}`));
      box.appendChild(makeEl("div", "item-meta", `Task ID: ${off.task_id || ""}`));
      const actions = makeEl("div", "row");
      const btnAcc = makeEl("button", "btn btn-ok", "Accept");
      btnAcc.type = "button";
      btnAcc.addEventListener("click", async () => {
        try {
          await apiJson(`/api/offers/${encodeURIComponent(off.id)}`, {
            method: "POST",
            json: { decision: "accept" },
          });
          showError("");
        } catch (err) {
          showError(err.message);
        }
      });
      const btnDec = makeEl("button", "btn btn-danger", "Decline");
      btnDec.type = "button";
      btnDec.addEventListener("click", async () => {
        try {
          await apiJson(`/api/offers/${encodeURIComponent(off.id)}`, {
            method: "POST",
            json: { decision: "decline" },
          });
          showError("");
        } catch (err) {
          showError(err.message);
        }
      });
      actions.appendChild(btnAcc);
      actions.appendChild(btnDec);
      box.appendChild(actions);
      container.appendChild(box);
    }
  }

  function renderTasks(tasks) {
    const container = $("tasks-list");
    clearNode(container);
    if (!tasks || tasks.length === 0) {
      container.appendChild(makeEl("div", "muted small", "No tasks yet."));
      return;
    }
    const items = tasks.slice().reverse();
    for (const t of items) {
      const card = makeEl("div", "item-card");
      const head = makeEl("div", "row between");
      head.appendChild(makeEl("strong", "", t.text || t.id));
      head.appendChild(makeEl("span", "badge", t.state || "unknown"));
      card.appendChild(head);
      if (t.question) {
        card.appendChild(makeEl("div", "item-meta", `Question: ${t.question}`));
      }
      if (t.answer) {
        card.appendChild(makeEl("div", "item-meta", `Answer: ${t.answer}`));
      }
      if (t.error) {
        card.appendChild(makeEl("div", "item-error", `Error: ${t.error}`));
      }
      container.appendChild(card);
    }
  }

  function formatBytes(n) {
    const num = Math.max(0, Number(n) || 0);
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
    if (num < 1024 * 1024 * 1024) return `${(num / (1024 * 1024)).toFixed(1)} MB`;
    return `${(num / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }

  function renderDownloads(entries, folder) {
    const dirEl = $("downloads-dir");
    if (dirEl) dirEl.textContent = folder || "";
    const container = $("downloads-list");
    if (!container) return;
    clearNode(container);
    if (!entries || entries.length === 0) {
      container.appendChild(makeEl("div", "muted small", "No downloads yet."));
      return;
    }
    const items = entries.slice(-20).reverse();
    for (const d of items) {
      const row = makeEl("div", "download-row");
      const sizeStr =
        d.state === "in progress" && d.total > 0
          ? `${formatBytes(d.bytes)} / ${formatBytes(d.total)}`
          : d.bytes > 0
            ? formatBytes(d.bytes)
            : d.total > 0
              ? formatBytes(d.total)
              : "";
      const stateStr = d.reason ? `${d.state} (${d.reason})` : String(d.state || "");
      row.appendChild(makeEl("span", "download-name", d.name || "download"));
      const meta = [sizeStr, stateStr].filter(Boolean).join(" · ");
      row.appendChild(makeEl("span", "download-meta", meta));
      container.appendChild(row);
    }
  }

  function renderLogs(entries) {
    const container = $("log-list");
    clearNode(container);
    if (!entries || entries.length === 0) {
      container.appendChild(makeEl("div", "muted small", "No actions logged yet."));
      return;
    }
    const items = entries.slice(-60).reverse();
    for (const e of items) {
      const row = makeEl("div", "log-row");
      const ts = e.ts ? new Date(e.ts * 1000).toLocaleTimeString() : "";
      const summary = [
        ts,
        e.event || "act",
        e.action?.kind || e.name || "",
        e.decision || "",
        e.status || "",
        e.detail || e.reason || e.error || "",
      ]
        .filter(Boolean)
        .join(" | ");
      row.textContent = summary;
      container.appendChild(row);
    }
  }

  async function refreshLauncherShot(hasShot) {
    const img = $("launcher-shot");
    if (!hasShot) {
      img.classList.add("hidden");
      return;
    }
    try {
      const resp = await apiFetch("/api/launcher/shot.jpg");
      if (resp.status === 204) {
        img.classList.add("hidden");
        return;
      }
      const blob = await resp.blob();
      if (launcherShotUrl) URL.revokeObjectURL(launcherShotUrl);
      launcherShotUrl = URL.createObjectURL(blob);
      img.src = launcherShotUrl;
      img.classList.remove("hidden");
    } catch (_err) {
      // Ignore transient shot errors.
    }
  }

  function renderLauncher(l) {
    if (!l) return;
    $("launcher-state").textContent = String(l.state || "idle");
    const detailParts = [];
    if (l.step) detailParts.push(`Step: ${l.step}`);
    if (l.message) detailParts.push(l.message);
    if (l.error) detailParts.push(`Error: ${l.error}`);
    $("launcher-detail").textContent = detailParts.join(" — ");

    const active = l.state === "running" || l.state === "waiting_boot";
    $("btn-launch").disabled = active || Boolean(currentState && currentState.stopped);
    $("btn-launch-abort").classList.toggle("hidden", !active);
    refreshLauncherShot(Boolean(l.has_screenshot));
  }

  async function refreshLiveShot() {
    if (!consoleToken) return;
    try {
      const resp = await apiFetch("/api/live.jpg");
      if (resp.status === 204) return;
      const blob = await resp.blob();
      if (liveObjectUrl) URL.revokeObjectURL(liveObjectUrl);
      liveObjectUrl = URL.createObjectURL(blob);
      const img = $("live-img");
      img.src = liveObjectUrl;
      img.classList.remove("hidden");
      $("live-placeholder").classList.add("hidden");
    } catch (_err) {
      // Ignore transient errors.
    }
  }

  function updateLivePolling(tasks) {
    const running = (tasks || []).some((t) => t.state === "running" || t.state === "starting");
    if (running && !liveTimer) {
      refreshLiveShot();
      liveTimer = window.setInterval(refreshLiveShot, 500); // ~2 fps while a task runs
    } else if (!running && liveTimer) {
      window.clearInterval(liveTimer);
      liveTimer = null;
    }
  }

  function renderState(st) {
    currentState = st;
    const paired = Boolean(st.paired);
    const badge = $("pairing-badge");
    badge.textContent = paired ? "Paired" : "Not paired";
    badge.className = paired ? "badge badge-ok" : "badge badge-warn";
    $("pairing-topic").textContent = st.topic ? `ntfy topic: ${st.topic}` : "Run: python -m sabha.skydive.hands pair";

    const stopped = Boolean(st.stopped);
    $("stop-banner").classList.toggle("hidden", !stopped);
    $("btn-resume").classList.toggle("hidden", !stopped);
    $("btn-stop").disabled = stopped;

    $("st-chrome").textContent = `${st.chrome || "down"} (${st.tabs || 0} tabs)`;
    renderConnection(st.connection);
    renderApprovals(st.pending_approvals);
    renderOffers(st.pending_offers);
    renderTasks(st.tasks);
    renderDownloads(st.downloads, st.downloads_dir);
    renderLogs(st.log);
    renderLauncher(st.launcher);
    updateLivePolling(st.tasks);
    if (st.has_live_shot) {
      refreshLiveShot();
    }

    if (!settingsDirty) {
      $("chk-accept-ui").checked = Boolean(st.accept_ui_tasks);
      $("inp-kaggle-url").value = st.kaggle_notebook_url || "";
      $("inp-hub-override").value = st.hub_url_override || "";
    }
  }

  async function startEventStream() {
    if (!consoleToken) return;
    while (true) {
      try {
        const resp = await apiFetch("/api/events");
        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buf = "";
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          const frames = buf.split("\n\n");
          buf = frames.pop() || "";
          for (const raw of frames) {
            const lines = raw.split("\n");
            let dataLine = "";
            for (const line of lines) {
              if (line.startsWith("data:")) {
                dataLine += line.slice(5).trim();
              }
            }
            if (!dataLine) continue;
            try {
              const ev = JSON.parse(dataLine);
              handleEvent(ev);
            } catch (_err) {
              // Ignore malformed event.
            }
          }
        }
      } catch (_err) {
        // Reconnect after brief pause.
      }
      await new Promise((r) => setTimeout(r, 1500));
    }
  }

  function handleEvent(ev) {
    if (!ev || !ev.type) return;
    if (ev.type === "state" && ev.data) {
      renderState(ev.data);
    } else if (ev.type === "connection" && ev.data) {
      renderConnection(ev.data);
    } else if (ev.type === "obs" && ev.data) {
      $("live-meta").textContent = `${ev.data.tab || ""} ${ev.data.url || ""}`.trim();
      refreshLiveShot();
    } else if (ev.type === "launcher" && ev.data) {
      renderLauncher(ev.data);
    } else {
      // Refresh full snapshot for approval/offer/task/log updates.
      apiJson("/api/state").then(renderState).catch(() => {});
    }
  }

  function wireControls() {
    $("btn-stop").addEventListener("click", async () => {
      try {
        await apiJson("/api/stop", { method: "POST", json: {} });
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    $("btn-resume").addEventListener("click", async () => {
      try {
        await apiJson("/api/resume", { method: "POST", json: {} });
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    $("task-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("task-input");
      const text = input.value.trim();
      if (!text) return;
      try {
        await apiJson("/api/tasks", { method: "POST", json: { text } });
        input.value = "";
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    $("msg-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("msg-input");
      const text = input.value.trim();
      if (!text) return;
      try {
        await apiJson("/api/message", { method: "POST", json: { text } });
        input.value = "";
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    $("chk-accept-ui").addEventListener("change", async () => {
      try {
        await apiJson("/api/settings", {
          method: "POST",
          json: { accept_ui_tasks: $("chk-accept-ui").checked },
        });
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    for (const id of ["inp-kaggle-url", "inp-hub-override"]) {
      $(id).addEventListener("input", () => {
        settingsDirty = true;
      });
    }

    $("btn-save-settings").addEventListener("click", async () => {
      try {
        await apiJson("/api/settings", {
          method: "POST",
          json: {
            accept_ui_tasks: $("chk-accept-ui").checked,
            kaggle_notebook_url: $("inp-kaggle-url").value.trim(),
            hub_url_override: $("inp-hub-override").value.trim(),
          },
        });
        settingsDirty = false;
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    $("btn-launch").addEventListener("click", async () => {
      try {
        await apiJson("/api/launcher/start", { method: "POST", json: {} });
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });

    $("btn-launch-abort").addEventListener("click", async () => {
      try {
        await apiJson("/api/launcher/stop", { method: "POST", json: {} });
        showError("");
      } catch (err) {
        showError(err.message);
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    extractTokenFromHash();
    wireControls();
    if (!consoleToken) {
      $("token-banner").classList.remove("hidden");
      return;
    }
    apiJson("/api/state")
      .then((st) => {
        renderState(st);
        startEventStream();
      })
      .catch((err) => {
        showError(`Failed to load console state: ${err.message}`);
      });
  });
})();
