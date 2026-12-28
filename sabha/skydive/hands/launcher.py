"""Deterministic, model-free Kaggle GPU box launcher (docs/SKYDIVE.md section 6).

Hard isolation invariants:
- Uses its own dedicated Chrome profile (`<home>/SabhaSkydive/chrome-launcher`), NEVER the agent
  profile (`chrome-agent`) and NEVER the user's own Chrome profile.
- Never observed by the model and never sent to the hub; failure screenshots stay in memory
  for the local console only.
- Finds UI controls strictly by visible text, aria-label, or accessible label — never brittle
  CSS class names.
- Presses "Run All" at most ONCE (never "Save & Run All"), then waits up to 25 minutes for a
  fresh rendezvous announcement carrying a NEW boot id.
- STOP aborts cleanly at any step and terminates the launcher Chrome process.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sabha.skydive.hands.cdp import CDPClient, CDPError, CDPSession
from sabha.skydive.hands.chrome import ChromeProcess

log = logging.getLogger("sabha.skydive.hands.launcher")

DEFAULT_STEP_TIMEOUT_S = 20.0
DEFAULT_SESSION_START_TIMEOUT_S = 60.0
DEFAULT_WAIT_BOOT_TIMEOUT_S = 25 * 60.0  # 25 minutes per SKYDIVE.md / spec

# Self-contained DOM inspection & interaction helpers evaluated in the launcher page.
# Uses ONLY visible text, aria-label, role, and <label> relationships (no CSS class selectors).
_LAUNCHER_DOM_JS = r"""
(() => {
  function norm(s) {
    return String(s || "").replace(/\s+/g, " ").trim();
  }
  function low(s) {
    return norm(s).toLowerCase();
  }
  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const cs = window.getComputedStyle(el);
    if (!cs || cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 1 && r.height >= 1;
  }
  function labelText(el) {
    const aria = norm(el.getAttribute("aria-label"));
    if (aria) return aria;
    const lblBy = norm(el.getAttribute("aria-labelledby"));
    if (lblBy) {
      const parts = lblBy.split(/\s+/).map(id => {
        const t = document.getElementById(id);
        return t ? norm(t.innerText || t.textContent) : "";
      }).filter(Boolean);
      if (parts.length) return norm(parts.join(" "));
    }
    if (el.labels && el.labels.length) {
      const parts = Array.from(el.labels).map(l => norm(l.innerText || l.textContent)).filter(Boolean);
      if (parts.length) return norm(parts.join(" "));
    }
    if (el.id) {
      try {
        const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (l) return norm(l.innerText || l.textContent);
      } catch (_e) {}
    }
    return norm(el.innerText || el.textContent || el.getAttribute("title") || el.value || "");
  }
  function allInteractive() {
    const nodes = document.querySelectorAll(
      'button, a, input, select, [role="button"], [role="menuitem"], [role="combobox"], [role="switch"], [role="checkbox"], [role="option"], [role="tab"]'
    );
    return Array.from(nodes).filter(isVisible);
  }
  function isDisabled(el) {
    return Boolean(el.disabled || el.getAttribute("aria-disabled") === "true");
  }
  function pageText() {
    return norm((document.body && (document.body.innerText || document.body.textContent)) || "");
  }
  function inspect() {
    const url = String(location.href || "");
    const text = pageText();
    const lowText = text.toLowerCase();
    const controls = allInteractive();
    const labels = controls.map(c => ({
      tag: c.tagName.toLowerCase(),
      role: low(c.getAttribute("role")),
      type: low(c.getAttribute("type")),
      label: labelText(c),
      text: norm(c.innerText || c.textContent || ""),
      disabled: isDisabled(c),
    }));

    const hasRunAll = labels.some(c => {
      const l = low(c.label);
      const t = low(c.text);
      return (l === "run all" || t === "run all") && !l.includes("save") && !t.includes("save");
    });
    const hasSessionOpts = labels.some(c => {
      const l = low(c.label);
      return l.includes("session options") || l === "settings" || l.includes("notebook options");
    });
    const hasAccel = labels.some(c => low(c.label).includes("accelerator")) || lowText.includes("accelerator");
    const hasStartSession = labels.some(c => {
      const l = low(c.label);
      return l === "start session" || l === "power on" || l === "start notebook";
    });
    const hasRunMenu = labels.some(c => low(c.label) === "run" && (c.tag === "button" || c.role === "button" || c.role === "menuitem"));

    const signedOutUrl = /\/account\/login|\/signin/i.test(url);
    const hasSignInControl = labels.some(c => {
      const l = low(c.label);
      return l === "sign in" || l === "log in" || l === "sign in with google" || l === "sign in with email";
    });
    const hasSignInText = /\bsign in\b|\blog in\b/.test(lowText) && /kaggle|account|password|continue/.test(lowText);

    const quotaHit = [
      "quota exceeded",
      "out of gpu quota",
      "weekly gpu quota",
      "reached your gpu quota",
      "no gpu quota remaining",
      "gpu quota limit",
      "exhausted your gpu quota",
    ].find(p => lowText.includes(p)) || "";

    const phoneHit = [
      "verify your phone",
      "phone verification",
      "verify phone number",
      "phone number to enable internet",
      "phone verification required",
    ].find(p => lowText.includes(p)) || "";

    const editorDetected = hasRunAll || hasSessionOpts || hasAccel || hasStartSession || hasRunMenu;
    const signedOut = signedOutUrl || ((hasSignInControl || hasSignInText) && !editorDetected);

    return {
      url,
      signedOut,
      quotaHit,
      phoneHit,
      editorDetected,
      hasRunAll,
      hasSessionOpts,
      hasAccel,
      hasStartSession,
      hasRunMenu,
    };
  }

  function openSessionOptions() {
    if (findAcceleratorControl()) return { ok: true, alreadyOpen: true };
    const controls = allInteractive();
    const btn = controls.find(c => {
      const l = low(labelText(c));
      return l.includes("session options") || l === "settings" || l.includes("notebook options");
    });
    if (!btn) return { ok: false, error: "Session options control not found" };
    btn.click();
    return { ok: true, clicked: labelText(btn) };
  }

  function findAcceleratorControl() {
    const controls = allInteractive();
    for (const c of controls) {
      const l = low(labelText(c));
      if (l.includes("accelerator") && (c.tagName === "SELECT" || c.getAttribute("role") === "combobox" || c.tagName === "BUTTON" || c.getAttribute("role") === "button")) {
        return c;
      }
    }
    // Fallback: label element containing "Accelerator" adjacent to a select/combobox.
    const allLabels = Array.from(document.querySelectorAll("label, span, div, h3, h4")).filter(isVisible);
    for (const lbl of allLabels) {
      if (low(lbl.innerText || lbl.textContent) === "accelerator") {
        const container = lbl.parentElement;
        if (container) {
          const ctrl = container.querySelector('select, [role="combobox"], button');
          if (ctrl && isVisible(ctrl)) return ctrl;
        }
      }
    }
    return null;
  }

  function isT4x2(text) {
    const t = low(text).replace(/[×*]/g, "x").replace(/\s+/g, " ");
    return t.includes("gpu t4 x2") || t.includes("gpu t4x2") || (t.includes("t4") && t.includes("x2"));
  }

  function readAccelerator() {
    const ctrl = findAcceleratorControl();
    if (!ctrl) return { found: false, value: "", isTarget: false };
    let val = "";
    if (ctrl.tagName === "SELECT") {
      const opt = ctrl.options && ctrl.selectedIndex >= 0 ? ctrl.options[ctrl.selectedIndex] : null;
      val = opt ? norm(opt.textContent || opt.value) : norm(ctrl.value);
    } else {
      val = norm(ctrl.innerText || ctrl.textContent || ctrl.value || ctrl.getAttribute("aria-label"));
    }
    return { found: true, value: val, isTarget: isT4x2(val), disabled: isDisabled(ctrl) };
  }

  function setAcceleratorT4x2() {
    const ctrl = findAcceleratorControl();
    if (!ctrl) return { ok: false, error: "Accelerator control not found" };
    if (isDisabled(ctrl)) return { ok: false, error: "Accelerator control is disabled" };
    if (ctrl.tagName === "SELECT") {
      const opts = Array.from(ctrl.options || []);
      const idx = opts.findIndex(o => isT4x2(o.textContent || o.value));
      if (idx < 0) return { ok: false, error: "GPU T4 x2 option not found in Accelerator select" };
      if (opts[idx].disabled) return { ok: false, error: "GPU T4 x2 option is disabled (quota?)" };
      ctrl.selectedIndex = idx;
      opts[idx].selected = true;
      ctrl.dispatchEvent(new Event("input", { bubbles: true }));
      ctrl.dispatchEvent(new Event("change", { bubbles: true }));
      return { ok: true, selected: norm(opts[idx].textContent) };
    }
    // Custom combobox/button: open it and select option by text.
    ctrl.click();
    const options = Array.from(document.querySelectorAll('[role="option"], [role="menuitem"], li, button')).filter(isVisible);
    const match = options.find(o => o !== ctrl && isT4x2(o.innerText || o.textContent || o.getAttribute("aria-label")));
    if (!match) return { ok: false, error: "GPU T4 x2 option not found after opening Accelerator menu" };
    if (isDisabled(match)) return { ok: false, error: "GPU T4 x2 option is disabled" };
    match.click();
    return { ok: true, selected: norm(match.innerText || match.textContent) };
  }

  function findInternetControl() {
    const controls = allInteractive();
    for (const c of controls) {
      const l = low(labelText(c));
      if (l.includes("internet") && (
        (c.tagName === "INPUT" && low(c.type) === "checkbox") ||
        c.getAttribute("role") === "switch" ||
        c.getAttribute("role") === "checkbox" ||
        c.tagName === "BUTTON"
      )) {
        return c;
      }
    }
    const allLabels = Array.from(document.querySelectorAll("label, span, div")).filter(isVisible);
    for (const lbl of allLabels) {
      const t = low(lbl.innerText || lbl.textContent);
      if (t === "internet" || t === "internet on" || t === "internet off") {
        const container = lbl.parentElement;
        if (container) {
          const ctrl = container.querySelector('input[type="checkbox"], [role="switch"], [role="checkbox"], button');
          if (ctrl && isVisible(ctrl)) return ctrl;
        }
      }
    }
    return null;
  }

  function isInternetOn(ctrl) {
    if (ctrl.tagName === "INPUT" && low(ctrl.type) === "checkbox") return Boolean(ctrl.checked);
    const aria = ctrl.getAttribute("aria-checked");
    if (aria === "true") return true;
    if (aria === "false") return false;
    const pressed = ctrl.getAttribute("aria-pressed");
    if (pressed === "true") return true;
    if (pressed === "false") return false;
    const txt = low(ctrl.innerText || ctrl.textContent || "");
    if (txt.includes("on") && !txt.includes("off")) return true;
    return false;
  }

  function readInternet() {
    const ctrl = findInternetControl();
    if (!ctrl) return { found: false, on: false };
    return { found: true, on: isInternetOn(ctrl), disabled: isDisabled(ctrl) };
  }

  function enableInternet() {
    const ctrl = findInternetControl();
    if (!ctrl) return { ok: false, error: "Internet toggle not found" };
    if (isInternetOn(ctrl)) return { ok: true, alreadyOn: true };
    if (isDisabled(ctrl)) return { ok: false, error: "Internet toggle is disabled" };
    ctrl.click();
    return { ok: true, on: isInternetOn(ctrl) };
  }

  function confirmModalIfPresent() {
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], dialog, [aria-modal="true"]')).filter(isVisible);
    for (const dlg of dialogs) {
      const btns = Array.from(dlg.querySelectorAll('button, [role="button"]')).filter(isVisible);
      const ok = btns.find(b => {
        const l = low(labelText(b));
        return l === "turn on" || l === "confirm" || l === "ok" || l === "yes" || l === "continue";
      });
      if (ok && !isDisabled(ok)) {
        ok.click();
        return { clicked: labelText(ok) };
      }
    }
    return { clicked: "" };
  }

  function checkStartSession() {
    const controls = allInteractive();
    const startBtn = controls.find(c => {
      const l = low(labelText(c));
      return (l === "start session" || l === "power on" || l === "start notebook") && !isDisabled(c);
    });
    if (startBtn) {
      startBtn.click();
      return { action: "started", label: labelText(startBtn) };
    }
    return { action: "already_active_or_absent" };
  }

  function findRunAllControl() {
    const controls = allInteractive();
    for (const c of controls) {
      const l = low(labelText(c));
      const t = low(c.innerText || c.textContent || "");
      // Explicitly exclude "Save & Run All" (which runs a separate batch commit).
      if (l.includes("save") || t.includes("save")) continue;
      if (l === "run all" || t === "run all") {
        return c;
      }
    }
    return null;
  }

  function checkRunAllReady() {
    const btn = findRunAllControl();
    if (!btn) return { found: false, enabled: false };
    return { found: true, enabled: !isDisabled(btn), label: labelText(btn) };
  }

  function pressRunAll() {
    let btn = findRunAllControl();
    if (!btn) {
      // Try opening a "Run" top menu if Run All lives inside it.
      const controls = allInteractive();
      const runMenu = controls.find(c => low(labelText(c)) === "run" && !isDisabled(c));
      if (runMenu) {
        runMenu.click();
        btn = findRunAllControl();
      }
    }
    if (!btn) return { ok: false, error: "Run All button not found" };
    if (isDisabled(btn)) return { ok: false, error: "Run All button is disabled" };
    btn.click();
    return { ok: true, label: labelText(btn) };
  }

  return {
    inspect,
    openSessionOptions,
    readAccelerator,
    setAcceleratorT4x2,
    readInternet,
    enableInternet,
    confirmModalIfPresent,
    checkStartSession,
    checkRunAllReady,
    pressRunAll,
  };
})()
"""


def _allowed_launcher_url(url: str, allow_origins: Collection[str]) -> tuple[bool, str]:
    cleaned = (url or "").strip()
    if not cleaned:
        return False, "kaggle_notebook_url is not configured"
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        return False, "kaggle_notebook_url is malformed"
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return False, "credentials in URL are not allowed"

    if allow_origins:
        netloc = f"[{host}]" if ":" in host else host
        default_port = 80 if scheme == "http" else 443
        origin = f"{scheme}://{netloc}" + (f":{port}" if port and port != default_port else "")
        norm_allowed = set()
        for a in allow_origins:
            ap = urlsplit(a.strip())
            ah = (ap.hostname or "").lower()
            an = f"[{ah}]" if ":" in ah else ah
            ad = 80 if ap.scheme == "http" else 443
            norm_allowed.add(f"{ap.scheme}://{an}" + (f":{ap.port}" if ap.port and ap.port != ad else ""))
        if origin in norm_allowed:
            return True, ""

    if scheme != "https":
        return False, "kaggle_notebook_url must use https://"
    if host not in ("www.kaggle.com", "kaggle.com"):
        return False, "kaggle_notebook_url must point to kaggle.com"
    return True, ""


WaitBootFn = Callable[[str, float, asyncio.Event], Awaitable[dict[str, Any] | None]]


class KaggleLauncher:
    """Deterministic state machine to boot the Sabha notebook in a separate launcher Chrome."""

    def __init__(
        self,
        *,
        profile_dir: str | os.PathLike[str],
        notebook_url_provider: Callable[[], str],
        wait_boot_fn: WaitBootFn,
        current_boot_provider: Callable[[], str] = lambda: "",
        agent_profile_dir: str | os.PathLike[str] | None = None,
        chrome_path: str | os.PathLike[str] | None = None,
        mode: str = "headless",
        allow_origins: Collection[str] | None = None,
        step_timeout_s: float = DEFAULT_STEP_TIMEOUT_S,
        session_start_timeout_s: float = DEFAULT_SESSION_START_TIMEOUT_S,
        wait_boot_timeout_s: float = DEFAULT_WAIT_BOOT_TIMEOUT_S,
        on_state_change: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        resolved_profile = Path(profile_dir).expanduser().resolve()
        if agent_profile_dir is not None:
            resolved_agent = Path(agent_profile_dir).expanduser().resolve()
            if resolved_profile == resolved_agent:
                raise ValueError("Launcher Chrome profile must be strictly separate from the agent profile")

        self.profile_dir = resolved_profile
        self._notebook_url_provider = notebook_url_provider
        self._wait_boot_fn = wait_boot_fn
        self._current_boot_provider = current_boot_provider
        self.chrome_path = chrome_path
        self.mode = mode
        self._allow_origins = frozenset(allow_origins or ())
        self.step_timeout_s = float(step_timeout_s)
        self.session_start_timeout_s = float(session_start_timeout_s)
        self.wait_boot_timeout_s = float(wait_boot_timeout_s)
        self._on_state_change = on_state_change

        self.state: str = "idle"
        self.step: str = ""
        self.message: str = ""
        self.error: str = ""
        self.last_screenshot: bytes | None = None
        self.new_boot: str = ""
        self.new_url: str = ""
        self.run_all_pressed: bool = False

        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[dict[str, Any]] | None = None

    def public_state(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "step": self.step,
            "message": self.message,
            "error": self.error,
            "has_screenshot": self.last_screenshot is not None,
            "new_boot": self.new_boot,
            "new_url": self.new_url,
            "run_all_pressed": self.run_all_pressed,
        }

    def _set_state(
        self,
        state: str,
        *,
        step: str | None = None,
        message: str = "",
        error: str = "",
    ) -> None:
        self.state = state
        if step is not None:
            self.step = step
        self.message = message
        self.error = error
        if self._on_state_change is not None:
            try:
                self._on_state_change(self.public_state())
            except Exception:
                log.exception("launcher state callback failed")

    def start_background(self) -> bool:
        if self._task is not None and not self._task.done():
            return False
        self._task = asyncio.create_task(self.launch(), name="skydive-launcher")
        return True

    async def abort(self) -> None:
        self._stop_event.set()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.state in ("running", "waiting_boot"):
            self._set_state("stopped", message="Launch aborted by STOP")

    async def launch(self, notebook_url: str | None = None) -> dict[str, Any]:
        """Run the full deterministic launch state machine; returns final `public_state()`."""
        self._stop_event.clear()
        self.last_screenshot = None
        self.new_boot = ""
        self.new_url = ""
        self.run_all_pressed = False

        url = (notebook_url if notebook_url is not None else self._notebook_url_provider()).strip()
        ok, reason = _allowed_launcher_url(url, self._allow_origins)
        if not ok:
            self._set_state("failed", step="validate_config", error=reason)
            return self.public_state()

        self._set_state("running", step="launch_chrome", message="Starting launcher Chrome…")
        chrome = ChromeProcess(
            profile_dir=self.profile_dir,
            chrome_path=self.chrome_path,
            mode=self.mode,
            window_size=(1280, 900),
        )
        cdp: CDPClient | None = None
        session: CDPSession | None = None

        try:
            self._check_stopped()
            ws_url = await asyncio.wait_for(chrome.start(), timeout=max(15.0, self.step_timeout_s))
            cdp = CDPClient(ws_url)
            await cdp.connect(timeout=self.step_timeout_s)
            await cdp.send("Browser.setDownloadBehavior", {"behavior": "deny"}, timeout=5.0)

            targets = await cdp.send("Target.getTargets", timeout=5.0)
            pages = [t for t in targets.get("targetInfos", []) if t.get("type") == "page"]
            if pages:
                target_id = str(pages[0]["targetId"])
            else:
                created = await cdp.send("Target.createTarget", {"url": "about:blank"}, timeout=5.0)
                target_id = str(created["targetId"])

            session = await cdp.attach(target_id, timeout=10.0)
            await session.send("Page.enable", timeout=5.0)
            await session.send("Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5.0)
            await session.send("Runtime.enable", timeout=5.0)
            await session.send(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                timeout=5.0,
            )

            # Step 1: Open notebook URL and wait for recognizable state.
            self._check_stopped()
            self._set_state("running", step="open_notebook", message="Opening Kaggle notebook…")
            load_ev = asyncio.Event()
            unsub_load = session.on("Page.loadEventFired", lambda _p: load_ev.set())
            try:
                nav = await session.send("Page.navigate", {"url": url}, timeout=self.step_timeout_s)
                if nav.get("errorText"):
                    await self._capture_failure(session)
                    self._set_state("failed", step="open_notebook", error=f"navigation failed: {nav['errorText']}")
                    return self.public_state()
                try:
                    await asyncio.wait_for(load_ev.wait(), timeout=min(self.step_timeout_s, 10.0))
                except TimeoutError:
                    pass
            finally:
                unsub_load()

            # Step 2: Poll until signed-out, quota/phone error, or editor UI is detected.
            self._set_state("running", step="detect_ui", message="Inspecting Kaggle page…")
            info = await self._wait_for_known_ui(session)
            if info is None:
                await self._capture_failure(session)
                self._set_state(
                    "unknown_ui",
                    step="detect_ui",
                    error="Kaggle notebook editor UI was not recognized before timeout",
                )
                return self.public_state()

            if info.get("signedOut"):
                await self._capture_failure(session)
                self._set_state(
                    "needs_login",
                    step="detect_ui",
                    error="Kaggle is signed out. Run: python -m sabha.skydive.hands login launcher",
                )
                return self.public_state()

            if info.get("quotaHit"):
                await self._capture_failure(session)
                self._set_state(
                    "quota_exceeded",
                    step="detect_ui",
                    error=f"Kaggle GPU quota exceeded ({info['quotaHit']})",
                )
                return self.public_state()

            if info.get("phoneHit"):
                await self._capture_failure(session)
                self._set_state(
                    "needs_phone_verification",
                    step="detect_ui",
                    error=f"Kaggle requires phone verification ({info['phoneHit']})",
                )
                return self.public_state()

            # Step 3: Open Session options & verify Accelerator = GPU T4 x2, Internet = on.
            self._check_stopped()
            self._set_state("running", step="session_options", message="Checking Session options (GPU T4 x2 & Internet)…")
            opened = await self._dom_call(session, "openSessionOptions()")
            if not isinstance(opened, dict) or not opened.get("ok"):
                await self._capture_failure(session)
                self._set_state(
                    "unknown_ui",
                    step="session_options",
                    error=(opened or {}).get("error", "could not open Session options"),
                )
                return self.public_state()
            await asyncio.sleep(0.15)

            # Verify / set Accelerator -> GPU T4 x2.
            accel = await self._dom_call(session, "readAccelerator()")
            if not isinstance(accel, dict) or not accel.get("found"):
                await self._capture_failure(session)
                self._set_state("unknown_ui", step="session_options", error="Accelerator selector not found")
                return self.public_state()
            if not accel.get("isTarget"):
                set_res = await self._dom_call(session, "setAcceleratorT4x2()")
                if not isinstance(set_res, dict) or not set_res.get("ok"):
                    await self._capture_failure(session)
                    err = (set_res or {}).get("error", "failed to select GPU T4 x2")
                    state_kind = "quota_exceeded" if "quota" in err.lower() else "failed"
                    self._set_state(state_kind, step="session_options", error=err)
                    return self.public_state()
                await asyncio.sleep(0.2)
                await self._dom_call(session, "confirmModalIfPresent()")
                await asyncio.sleep(0.2)
                # Re-check warnings and verify Accelerator actually changed.
                err_state = await self._check_error_banners(session, "session_options")
                if err_state is not None:
                    return err_state
                accel_after = await self._dom_call(session, "readAccelerator()")
                if not isinstance(accel_after, dict) or not accel_after.get("isTarget"):
                    await self._capture_failure(session)
                    self._set_state(
                        "failed",
                        step="session_options",
                        error=f"Accelerator did not switch to GPU T4 x2 (reads {accel_after!r})",
                    )
                    return self.public_state()

            # Verify / set Internet -> on.
            self._check_stopped()
            net = await self._dom_call(session, "readInternet()")
            if not isinstance(net, dict) or not net.get("found"):
                await self._capture_failure(session)
                self._set_state("unknown_ui", step="session_options", error="Internet toggle not found")
                return self.public_state()
            if not net.get("on"):
                en_res = await self._dom_call(session, "enableInternet()")
                if not isinstance(en_res, dict) or not en_res.get("ok"):
                    await self._capture_failure(session)
                    self._set_state(
                        "failed",
                        step="session_options",
                        error=(en_res or {}).get("error", "failed to enable Internet"),
                    )
                    return self.public_state()
                await asyncio.sleep(0.2)
                await self._dom_call(session, "confirmModalIfPresent()")
                await asyncio.sleep(0.2)
                err_state = await self._check_error_banners(session, "session_options")
                if err_state is not None:
                    return err_state
                net_after = await self._dom_call(session, "readInternet()")
                if not isinstance(net_after, dict) or not net_after.get("on"):
                    await self._capture_failure(session)
                    self._set_state("failed", step="session_options", error="Internet toggle stayed off")
                    return self.public_state()

            # Step 4: Start session if idle.
            self._check_stopped()
            self._set_state("running", step="start_session", message="Starting notebook session if idle…")
            await self._dom_call(session, "checkStartSession()")
            ready_ok = await self._wait_for_run_all_enabled(session)
            if not ready_ok:
                err_state = await self._check_error_banners(session, "start_session")
                if err_state is not None:
                    return err_state
                await self._capture_failure(session)
                self._set_state("failed", step="start_session", error="Session did not become ready for Run All")
                return self.public_state()

            # Step 5: Record old boot id, then press Run All EXACTLY ONCE.
            self._check_stopped()
            old_boot = str(self._current_boot_provider() or "")
            self._set_state("running", step="run_all", message="Pressing Run All…")
            if not self.run_all_pressed:
                run_res = await self._dom_call(session, "pressRunAll()")
                if not isinstance(run_res, dict) or not run_res.get("ok"):
                    await self._capture_failure(session)
                    self._set_state(
                        "failed",
                        step="run_all",
                        error=(run_res or {}).get("error", "Run All failed"),
                    )
                    return self.public_state()
                self.run_all_pressed = True

            # Step 6: Wait for a rendezvous announcement with a NEW boot id (up to 25 min).
            self._check_stopped()
            self._set_state(
                "waiting_boot",
                step="wait_boot",
                message="Notebook running; waiting for the new GPU box announcement…",
            )
            doc = await self._wait_boot_fn(old_boot, self.wait_boot_timeout_s, self._stop_event)
            if self._stop_event.is_set():
                self._set_state("stopped", step="wait_boot", message="Launch aborted by STOP")
                return self.public_state()
            if doc is None:
                await self._capture_failure(session)
                self._set_state(
                    "failed",
                    step="wait_boot",
                    error="Timed out waiting for a new GPU box rendezvous announcement",
                )
                return self.public_state()

            self.new_boot = str(doc.get("box") or "")
            self.new_url = str(doc.get("url") or "")
            self._set_state(
                "ready",
                step="done",
                message=f"GPU box ready ({self.new_url})",
            )
            return self.public_state()

        except asyncio.CancelledError:
            self._set_state("stopped", message="Launch aborted by STOP")
            return self.public_state()
        except Exception as exc:
            if session is not None:
                await self._capture_failure(session)
            self._set_state("failed", error=str(exc))
            return self.public_state()
        finally:
            if cdp is not None:
                if not chrome.reused and cdp.connected:
                    try:
                        await cdp.send("Browser.close", timeout=2.0)
                    except CDPError:
                        pass
                await cdp.close()
            await chrome.close()

    # ------------------------------------------------------------------ internal helpers

    def _check_stopped(self) -> None:
        if self._stop_event.is_set():
            raise asyncio.CancelledError("STOP requested")

    async def _dom_call(self, session: CDPSession, call_expr: str) -> Any:
        self._check_stopped()
        expr = f"({_LAUNCHER_DOM_JS}).{call_expr}"
        res = await session.send(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": False},
            timeout=self.step_timeout_s,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            msg = details.get("exception", {}).get("description") or details.get("text") or "JS error"
            raise RuntimeError(f"launcher DOM eval error: {msg}")
        return (res.get("result") or {}).get("value")

    async def _wait_for_known_ui(self, session: CDPSession) -> dict[str, Any] | None:
        deadline = time.monotonic() + self.step_timeout_s
        while time.monotonic() < deadline:
            self._check_stopped()
            info = await self._dom_call(session, "inspect()")
            if isinstance(info, dict):
                if info.get("signedOut") or info.get("quotaHit") or info.get("phoneHit") or info.get("editorDetected"):
                    return info
            await asyncio.sleep(0.2)
        return None

    async def _check_error_banners(self, session: CDPSession, step: str) -> dict[str, Any] | None:
        info = await self._dom_call(session, "inspect()")
        if not isinstance(info, dict):
            return None
        if info.get("quotaHit"):
            await self._capture_failure(session)
            self._set_state("quota_exceeded", step=step, error=f"Kaggle GPU quota exceeded ({info['quotaHit']})")
            return self.public_state()
        if info.get("phoneHit"):
            await self._capture_failure(session)
            self._set_state(
                "needs_phone_verification",
                step=step,
                error=f"Kaggle requires phone verification ({info['phoneHit']})",
            )
            return self.public_state()
        return None

    async def _wait_for_run_all_enabled(self, session: CDPSession) -> bool:
        deadline = time.monotonic() + self.session_start_timeout_s
        while time.monotonic() < deadline:
            self._check_stopped()
            info = await self._dom_call(session, "inspect()")
            if isinstance(info, dict) and (info.get("quotaHit") or info.get("phoneHit")):
                return False
            st = await self._dom_call(session, "checkRunAllReady()")
            if isinstance(st, dict) and st.get("found") and st.get("enabled"):
                return True
            if isinstance(info, dict) and info.get("hasRunMenu") and not info.get("hasStartSession"):
                return True
            await asyncio.sleep(0.25)
        return False

    async def _capture_failure(self, session: CDPSession) -> None:
        """Capture a failure screenshot for the local console ONLY (never sent to hub/model)."""
        try:
            res = await session.send(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 70, "fromSurface": True},
                timeout=3.0,
            )
            b64 = res.get("data")
            if isinstance(b64, str) and b64:
                self.last_screenshot = base64.b64decode(b64)
        except Exception:
            pass
