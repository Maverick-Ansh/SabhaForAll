import { h, icon, autogrow } from './dom.js';
import { get, put, post, del, getToken } from './api.js';
import { toast } from './notify.js';
import { md } from './md.js';
import { nav } from './nav.js';
import {
  iraAvatar,
  createIraStage,
  stripEmotionTags,
  AVATAR_LIST,
  savedAvatarId,
  EMOTIONS,
  emotionLabel,
} from './ira_avatar.js';

const base = '/api/ira';
const tabs = ['Assistant', 'Today & Tasks', 'Memory', 'Connections', 'Fleet & Spin-Up'];
// One line per mood for the expression chips (acted, and spoken when Auto-voice is on).
const MOOD_LINES = {
  happy: '[happy] That honestly makes me so happy!',
  laugh: '[laugh] Haha, okay, that was a good one!',
  surprised: '[surprised] Whoa, wait, really?',
  curious: '[curious] Ooh, tell me more about that.',
  think: '[think] Hmm, let me think about that for a second.',
  focused: '[focused] Alright, locking in. Let us get this done.',
  concerned: '[concerned] Hey, that sounds hard. I am right here with you.',
  sad: '[sad] Oh no. I am really sorry to hear that.',
  playful: '[playful] Guess who already cleared half your list?',
  proud: '[proud] You did it. I am so proud of you!',
  shy: '[shy] Aw, stop it, you are making me blush.',
  excited: '[excited] Yes! Let us go!',
  warm: '[warm] It is always good to see you.',
};
const rates = [
  ['-10%', '0.9×'],
  ['+0%', '1.0×'],
  ['+10%', '1.1×'],
];
const date = (ts) =>
  new Date(ts * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
const row = (...children) => h('div.is-row', null, children);
const small = (text) => h('span.is-note', null, text);
const title = (text) => h('h3', null, text);
const card = (...children) => h('article.is-card', null, children);
const fail = (e) => toast(e.message || 'Something went wrong', { tone: 'coral' });
function button(label, click, cls = '') {
  return h(
    'button',
    {
      type: 'button',
      class: cls,
      onclick: async (e) => {
        try {
          await click(e);
        } catch (err) {
          fail(err);
        }
      },
    },
    label,
  );
}
function select(label, options, change) {
  return h(
    'select',
    { 'aria-label': label, onchange: change },
    options.map(([value, text]) => h('option', { value }, text)),
  );
}
function mark(node, on) {
  node.classList.toggle('is-on', on);
  node.setAttribute('aria-pressed', String(on));
}
function auth() {
  return getToken() ? { Authorization: 'Bearer ' + getToken() } : {};
}

export function createIra() {
  const el = h('section.view.ira-view');
  let active = false,
    data,
    tab = 0,
    timer,
    poll = 0,
    feedEpoch = 0,
    lastFeed = 0;
  let full = null; // the full-screen talk overlay while it is open
  let busy = false,
    speaking = false,
    dreaming = false,
    handsFree = false,
    micActive = false,
    sttBusy = false,
    recognition,
    stream,
    filteredStream,
    audioNodes = [],
    recorder,
    recChunks = [],
    recStartedTs = 0,
    meterFrame,
    restart,
    endpointTimer,
    cooldownTimer,
    cooldownUntil = 0;
  let noiseMode = localStorage.getItem('sabha.ira.noise') || 'strict';
  let vadNoiseFloor = 0.015,
    vadVoiceStreakMs = 0,
    vadLastVoiceTs = 0,
    vadSpeechSeen = false,
    vadLastFrameTs = 0;
  const NOISE_PROFILES = {
    auto: { snr: 2.3, minVoice: 0.022, minRatio: 0.4, silenceMs: 980, startMs: 140 },
    strict: { snr: 3.1, minVoice: 0.032, minRatio: 0.48, silenceMs: 900, startMs: 180 },
    max: { snr: 4.3, minVoice: 0.048, minRatio: 0.56, silenceMs: 850, startMs: 220 },
  };
  const noiseCfg = () => NOISE_PROFILES[noiseMode] || NOISE_PROFILES.strict;
  const useNeuralStt = () => Boolean(data?.stt?.available && typeof MediaRecorder !== 'undefined');
  let mode = 'chat',
    filter = 'All',
    feed = {},
    chatKey = '',
    taskKey = '',
    approvalKey = '',
    captionTimer;
  let avatar = AVATAR_LIST.find((a) => a.id === savedAvatarId());
  let voiceEpoch = 0,
    pendingConfig = 0,
    configWrites = Promise.resolve();
  const deepLink = new URLSearchParams(location.search);
  let answer = deepLink.get('voice') === '1';
  const name = h('h1'),
    role = small(''),
    mood = h('span.is-state'),
    emotion = h('span.is-tag', null, 'Calm');
  const caption = h('div.is-caption', { 'aria-live': 'polite' });
  function show(text, ms = 5000) {
    clearTimeout(captionTimer);
    caption.textContent = stripEmotionTags(text);
    if (ms)
      captionTimer = setTimeout(() => {
        caption.textContent = '';
      }, ms);
  }
  const stage = createIraStage({
    onCaption: show,
    onPoke: () => speak(avatar.intro),
    onEmotion: (v) => {
      emotion.textContent = emotionLabel(v);
      full?.sync();
    },
  });
  stage.setActive(false);
  const voice = select('Voice', [], () => {
    saveConfig({ voice: voice.value });
    speak('[warm] This is how I sound. Ready when you are.');
  });
  const speed = select('Speech speed', rates, () => {
    silence();
    saveConfig({ speech_rate: speed.value });
  });
  const noiseFilter = select(
    'Noise cancellation',
    [
      ['auto', 'Noise gate: Auto'],
      ['strict', 'Noise gate: Strict'],
      ['max', 'Noise gate: Max (fan/AC)'],
    ],
    () => {
      noiseMode = noiseFilter.value;
      localStorage.setItem('sabha.ira.noise', noiseMode);
      show('Noise gate set to ' + noiseMode, 2500);
    },
  );
  noiseFilter.value = noiseMode;
  const auto = h('input', {
    type: 'checkbox',
    onchange: () => {
      if (!auto.checked) silence();
      saveConfig({ voice_autoplay: auto.checked });
    },
  });
  const stop = button('Stop voice', silence, 'is-stop');
  const call = button('', () => (micActive && handsFree ? closeMic() : startMic(true)), 'is-primary is-call');
  const meter = h(
    'div.is-meter',
    { 'aria-hidden': 'true' },
    Array.from({ length: 19 }, () => h('i')),
  );
  const cast = h(
    'div.is-cast',
    null,
    AVATAR_LIST.map((a) =>
      button([iraAvatar(34, 'idle', a.id), a.name], () => {
        silence();
        setCast(a.id);
        voice.value = a.voice;
        saveConfig({ avatar: a.id, voice: a.voice });
        if (auto.checked) speak(a.intro);
        else show(a.intro);
      }),
    ),
  );
  const moods = h(
    'div.is-moods',
    { role: 'group', 'aria-label': 'Try an expression' },
    EMOTIONS.filter((e) => MOOD_LINES[e.id]).map((e) =>
      button(e.label, () => {
        const line = MOOD_LINES[e.id];
        stage.act(e.id, 3600);
        if (auto.checked) speak(line);
        else show(line, 3600);
      }),
    ),
  );
  function setCast(id) {
    avatar = AVATAR_LIST.find((a) => a.id === id) || AVATAR_LIST[0];
    stage.setAvatar(avatar.id);
    setMode(mode);
    name.textContent = avatar.name;
    role.textContent = avatar.role;
    if (data) chatKey = '';
    Array.from(cast.children).forEach((b, i) => mark(b, AVATAR_LIST[i] === avatar));
    full?.sync();
  }

  // Full screen: the companion fills the phone or laptop screen like a video call, her words under her,
  // with talk, type and stop. The same stage (its GPU frames, its voice) and caption move into the
  // overlay and back, so nothing reloads; the big stage fetches the HD frames by itself.
  const fullOpen = button(icon('expand', 15), () => enterFull(), 'is-full-open');
  fullOpen.title = 'Talk full screen';
  fullOpen.setAttribute('aria-label', 'Talk full screen');
  stage.el.append(fullOpen);
  function enterFull() {
    if (full || !active) return;
    const home = stage.el.parentNode,
      capNext = caption.nextSibling;
    const fname = h('strong'),
      frole = small(''),
      fstate = h('span.ira-full-state'),
      typed = h('input', { type: 'text', 'aria-label': 'Message', enterkeyhint: 'send', autocomplete: 'off' });
    const say = () => {
      const text = typed.value.trim();
      if (!text || busy) return;
      typed.value = '';
      input.value = text;
      submit().catch(fail);
    };
    typed.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing) {
        e.preventDefault();
        say();
      }
    });
    const talk = button('', () => (micActive && handsFree ? closeMic() : startMic(true)), 'is-primary ira-full-talk');
    const hush = button([icon('stop', 14), 'Stop'], silence, 'ira-full-hush');
    const close = button(icon('shrink', 18), () => exitFull(), 'ira-full-close');
    close.title = 'Leave full screen (Esc)';
    close.setAttribute('aria-label', 'Leave full screen');
    const send = button(icon('send', 17), say, 'ira-full-send');
    send.setAttribute('aria-label', 'Send');
    const place = h('div.ira-full-stage');
    const bottom = h(
      'footer.ira-full-bottom',
      null,
      caption,
      h('div.ira-full-bar', null, talk, h('div.ira-full-type', null, typed, send), hush),
    );
    const overlay = h(
      'div.ira-full',
      { role: 'dialog', 'aria-modal': 'true' },
      h('div.ira-full-sky', { 'aria-hidden': 'true' }),
      h('header.ira-full-top', null, h('div.ira-full-who', null, fname, frole), fstate, close),
      place,
      bottom,
    );
    place.append(stage.el);
    document.body.append(overlay);
    document.documentElement.classList.add('is-ira-full');
    let lock = null;
    navigator.wakeLock?.request('screen').then(
      (l) => (full ? (lock = l) : l.release()),
      () => {},
    );
    const onKey = (e) => {
      if (e.key === 'Escape' && !document.fullscreenElement) exitFull();
    };
    const onFs = () => {
      if (!document.fullscreenElement && full?.fs) exitFull();
    };
    addEventListener('keydown', onKey);
    document.addEventListener('fullscreenchange', onFs);
    full = {
      fs: false,
      sync() {
        overlay.dataset.avatar = avatar.id;
        overlay.dataset.state = stage.getState();
        overlay.setAttribute('aria-label', avatar.name + ', full screen');
        fname.textContent = avatar.name;
        frole.textContent = avatar.role;
        fstate.textContent = speaking ? emotion.textContent : mood.textContent;
        typed.placeholder = 'Type to ' + avatar.name + '…';
        talk.replaceChildren(icon('mic', 18), micActive && handsFree ? 'End call' : 'Talk');
        mark(talk, micActive && handsFree);
        hush.hidden = !speaking;
      },
      teardown() {
        removeEventListener('keydown', onKey);
        document.removeEventListener('fullscreenchange', onFs);
        lock?.release().catch(() => {});
        if (document.fullscreenElement === overlay) document.exitFullscreen().catch(() => {});
        home.insertBefore(caption, capNext); // the stage sat right before the caption
        home.insertBefore(stage.el, caption);
        overlay.remove();
        document.documentElement.classList.remove('is-ira-full');
      },
    };
    full.sync();
    overlay.requestFullscreen?.({ navigationUI: 'hide' }).then(
      () => full && (full.fs = true),
      () => {},
    );
    close.focus({ preventScroll: true });
  }
  function exitFull() {
    if (!full) return;
    const f = full;
    full = null;
    f.teardown();
    fullOpen.focus({ preventScroll: true });
  }
  const services = h('div.is-services');
  const left = h(
    'aside.is-presence',
    null,
    h('div.is-identity', null, name, role, row(mood, emotion, stop)),
    stage.el,
    caption,
    cast,
    moods,
    h('div.is-audio', null, voice, speed, noiseFilter, h('label', null, auto, 'Auto-voice')),
    call,
    meter,
    row(
      button('Morning brief aloud', () => brief(true)),
      button([icon('spark'), 'Dream'], dream),
      button([icon('bell'), 'Ring phone'], ring),
    ),
    services,
  );
  const navBar = h(
    'nav.is-tabs',
    { 'aria-label': 'Ira workspace' },
    tabs.map((t, i) => button(t, () => open(i))),
  );
  const pulse = h('div.is-pulse'),
    approvals = h('div.is-approvals'),
    thread = h('div.is-thread', { role: 'log' });
  const body = h('div.is-body'),
    workspace = h('section.is-work', null, navBar, body);
  el.append(h('div.is-studio', null, left, workspace));
  stage.attachParallax(el);

  function status() {
    const state = speaking
      ? 'speaking'
      : dreaming
        ? 'dreaming'
        : busy || sttBusy
          ? 'thinking'
          : micActive
            ? 'listening'
            : data?.mood || 'idle';
    mood.textContent =
      state === 'idle'
        ? 'Ready'
        : state === 'listening' && recorder?.state === 'recording'
          ? 'hearing you'
          : sttBusy
            ? 'transcribing'
            : state;
    stage.setState(state);
    stop.hidden = !speaking;
    full?.sync();
    send.disabled = busy;
    call.textContent = micActive && handsFree ? 'End hands-free call' : 'Hands-free voice call';
    mark(call, micActive && handsFree);
    mark(mic, micActive);
    mic.title = micActive ? 'Stop listening' : 'Speak';
    meter.hidden = !micActive;
  }
  function resumeCallAfterTurn() {
    if (!micActive || !handsFree || !active) return;
    clearTimeout(cooldownTimer);
    cooldownUntil = Date.now() + 450;
    cooldownTimer = setTimeout(() => {
      if (!micActive || !handsFree || !active || speaking || busy || sttBusy) return;
      if (useNeuralStt()) {
        show('Listening (noise-filtered)…', 0);
        status();
      } else {
        launchBrowserRec();
      }
    }, 450);
  }
  function silence() {
    voiceEpoch++;
    stage.stopAudio();
    speaking = false;
    show('');
    status();
    if (micActive && handsFree) resumeCallAfterTurn();
  }
  function speak(raw) {
    if (!active || !raw) return;
    const text = raw
      .replace(/https?:\/\/\S+/g, '')
      .replace(/[#*_`>]/g, '')
      .trim();
    if (!stripEmotionTags(text)) return;
    // Pause STT while Ira speaks so her own voice never echoes into the mic
    pauseCaptureForTurn();
    speaking = true;
    status();
    const epoch = ++voiceEpoch,
      selected = voice.value,
      rate = speed.value;
    show(text.split(/\s+/).slice(0, 18).join(' '), 0);
    stage.stream(
      text,
      async (chunk, signal) => {
        const res = await fetch(base + '/speak', {
          method: 'POST',
          signal,
          headers: { ...auth(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: chunk, voice: selected, rate, sync: true }),
        });
        if (!res.ok) throw Error('Speech service offline');
        return res.json();
      },
      rate,
      () => {
        if (voiceEpoch === epoch) {
          speaking = false;
          status();
          show('', 1);
          resumeCallAfterTurn();
        }
      },
    );
  }
  function pauseCaptureForTurn() {
    clearTimeout(restart);
    clearTimeout(endpointTimer);
    vadVoiceStreakMs = 0;
    vadSpeechSeen = false;
    if (recognition) {
      const old = recognition;
      recognition = null;
      try {
        old.abort();
      } catch {}
    }
    if (recorder && recorder.state !== 'inactive') {
      const oldRec = recorder;
      recorder = null;
      recChunks = [];
      try {
        oldRec.onstop = null;
        oldRec.stop();
      } catch {}
    }
  }
  function closeMic() {
    clearTimeout(restart);
    clearTimeout(endpointTimer);
    clearTimeout(cooldownTimer);
    micActive = false;
    handsFree = false;
    sttBusy = false;
    pauseCaptureForTurn();
    cancelAnimationFrame(meterFrame);
    audioNodes.forEach((n) => {
      try {
        n.disconnect();
      } catch {}
    });
    audioNodes = [];
    stream?.getTracks().forEach((t) => t.stop());
    stream = null;
    filteredStream = null;
    stage.setMicLevel(0);
    mic.style.removeProperty('--volume');
    show('');
    status();
  }
  function pickMime() {
    if (typeof MediaRecorder === 'undefined') return '';
    for (const m of ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4']) {
      if (MediaRecorder.isTypeSupported(m)) return m;
    }
    return '';
  }
  async function transcribeBlob(blob) {
    if (!blob || blob.size < 600) return;
    sttBusy = true;
    show('Denoising & transcribing…', 0);
    status();
    try {
      const lang = encodeURIComponent(navigator.language || 'en-US');
      const res = await fetch(base + '/listen?lang=' + lang, {
        method: 'POST',
        headers: { ...auth(), 'Content-Type': blob.type || 'audio/webm' },
        body: blob,
      });
      if (!res.ok) throw Error('STT HTTP ' + res.status);
      const out = await res.json();
      sttBusy = false;
      const text = (out.text || '').trim();
      if (out.speech && text && micActive) {
        input.value = text;
        fit();
        if (!handsFree) closeMic();
        await submit(text, { voice: true });
      } else {
        if (!handsFree) {
          closeMic();
          show('No clear speech detected (background noise filtered).', 3000);
        } else if (micActive) {
          show('Listening (noise-filtered)…', 0);
          status();
        }
      }
    } catch (e) {
      sttBusy = false;
      status();
      if (micActive) {
        toast('Studio STT unavailable, switching to browser speech');
        if (data?.stt) data.stt.available = false;
        if (handsFree) launchBrowserRec();
        else closeMic();
      }
    }
  }
  function beginNeuralClip() {
    if (!filteredStream || recorder || sttBusy || busy || speaking) return;
    const mime = pickMime();
    try {
      const r = new MediaRecorder(filteredStream, mime ? { mimeType: mime } : undefined);
      recorder = r;
      recChunks = [];
      recStartedTs = Date.now();
      r.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) recChunks.push(ev.data);
      };
      r.onstop = () => {
        const chunks = recChunks;
        recChunks = [];
        if (recorder === r) recorder = null;
        if (!micActive || busy || speaking) return;
        const blob = new Blob(chunks, { type: mime || 'audio/webm' });
        transcribeBlob(blob).catch(fail);
      };
      r.start(150);
      show('Hearing you…', 0);
      status();
    } catch (e) {
      recorder = null;
      if (data?.stt) data.stt.available = false;
      launchBrowserRec();
    }
  }
  function finishNeuralClip() {
    if (!recorder || recorder.state === 'inactive') return;
    try {
      recorder.stop();
    } catch {}
    status();
  }
  function launchBrowserRec() {
    if (!micActive || busy || speaking || sttBusy) return;
    const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Speech) return;
    pauseCaptureForTurn();
    const rec = (recognition = new Speech());
    // Single-utterance turn mode + silence endpointing prevents endless noisy run-on
    rec.continuous = false;
    rec.interimResults = true;
    rec.lang = navigator.language || 'en-US';
    let latestTranscript = '';
    let committed = false;
    const commitTurn = (fromFinal) => {
      clearTimeout(endpointTimer);
      if (committed || rec !== recognition || busy || speaking) return;
      const text = latestTranscript.trim();
      const words = text.split(/\s+/).filter(Boolean);
      // Reject phantom single-word background noise when spectral VAD never confirmed voice
      if (!text || (!vadSpeechSeen && !fromFinal && words.length < 2)) return;
      if (!vadSpeechSeen && words.length === 1 && text.length <= 4) return;
      committed = true;
      pauseCaptureForTurn();
      input.value = text;
      fit();
      if (!handsFree) closeMic();
      submit(text, { voice: true }).catch(fail);
    };
    rec.onresult = (e) => {
      if (rec !== recognition || busy || speaking) return;
      let transcript = '',
        hasFinal = false;
      for (let i = 0; i < e.results.length; i++) {
        const alt = e.results[i][0];
        if (e.results[i].isFinal && typeof alt.confidence === 'number' && alt.confidence > 0 && alt.confidence < 0.35 && !vadSpeechSeen) {
          continue;
        }
        transcript += alt.transcript;
        hasFinal ||= e.results[i].isFinal;
      }
      latestTranscript = transcript.trim();
      if (!latestTranscript) return;
      input.value = latestTranscript;
      fit();
      clearTimeout(endpointTimer);
      if (hasFinal) {
        commitTurn(true);
      } else {
        const delay = /[.?!]$/.test(latestTranscript) ? 750 : 1150;
        endpointTimer = setTimeout(() => commitTurn(false), delay);
      }
    };
    rec.onerror = (e) => {
      if (rec !== recognition) return;
      if (e.error === 'no-speech' || e.error === 'aborted') return;
      closeMic();
      toast('Microphone stopped · ' + e.error);
    };
    rec.onend = () => {
      if (rec !== recognition) return;
      recognition = null;
      if (!committed && latestTranscript.trim() && (vadSpeechSeen || latestTranscript.trim().split(/\s+/).length >= 2)) {
        const text = latestTranscript.trim();
        committed = true;
        input.value = text;
        fit();
        if (!handsFree) closeMic();
        submit(text, { voice: true }).catch(fail);
        return;
      }
      if (micActive && handsFree && active && !busy && !speaking && !sttBusy) {
        restart = setTimeout(launchBrowserRec, 280);
      } else if (!handsFree && !committed) {
        closeMic();
      }
    };
    try {
      rec.start();
    } catch (e) {
      closeMic();
      fail(e);
    }
  }
  async function setupAudioPipeline() {
    const ctx = stage.unlock();
    if (!ctx || !navigator.mediaDevices) return false;
    const tracks = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    if (!micActive) {
      tracks.getTracks().forEach((t) => t.stop());
      return false;
    }
    stream = tracks;
    const src = ctx.createMediaStreamSource(stream);
    // Voice-band Studio DSP: 85Hz high-pass removes AC/fan rumble; 3800Hz low-pass strips hiss/clicks
    const hp = ctx.createBiquadFilter();
    hp.type = 'highpass';
    hp.frequency.value = 85;
    hp.Q.value = 0.707;
    const lp = ctx.createBiquadFilter();
    lp.type = 'lowpass';
    lp.frequency.value = 3800;
    lp.Q.value = 0.707;
    const comp = ctx.createDynamicsCompressor();
    comp.threshold.value = -24;
    comp.knee.value = 20;
    comp.ratio.value = 4;
    comp.attack.value = 0.005;
    comp.release.value = 0.12;
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    analyser.smoothingTimeConstant = 0.35;
    const dest = ctx.createMediaStreamDestination();
    src.connect(hp);
    hp.connect(lp);
    lp.connect(comp);
    comp.connect(analyser);
    comp.connect(dest);
    audioNodes = [src, hp, lp, comp, analyser, dest];
    filteredStream = dest.stream;

    const wave = new Float32Array(analyser.fftSize);
    const freq = new Uint8Array(analyser.frequencyBinCount);
    const binHz = ctx.sampleRate / analyser.fftSize;
    const loBin = Math.max(1, Math.floor(180 / binHz));
    const hiBin = Math.min(freq.length - 1, Math.ceil(3400 / binHz));
    const levels = Array(19).fill(0);
    vadNoiseFloor = 0.014;
    vadVoiceStreakMs = 0;
    vadSpeechSeen = false;
    vadLastFrameTs = performance.now();

    function measure(ts) {
      if (!micActive) return;
      const dtMs = Math.min(80, Math.max(8, ts - vadLastFrameTs));
      vadLastFrameTs = ts;
      analyser.getFloatTimeDomainData(wave);
      analyser.getByteFrequencyData(freq);
      let sum = 0;
      for (const v of wave) sum += v * v;
      const rms = Math.sqrt(sum / wave.length);
      let voiceSum = 0,
        totalSum = 1e-3;
      for (let i = 1; i < freq.length; i++) {
        const val = freq[i] / 255;
        totalSum += val;
        if (i >= loBin && i <= hiBin) voiceSum += val;
      }
      const voiceAvg = voiceSum / Math.max(1, hiBin - loBin + 1);
      const voiceRatio = voiceSum / totalSum;
      const cfg = noiseCfg();
      const gated = speaking || busy || sttBusy || Date.now() < cooldownUntil;

      // Adapt room noise floor only when idle and quiet
      if (!gated && !recorder) {
        const alpha = voiceAvg < vadNoiseFloor ? 0.08 : 0.015;
        vadNoiseFloor = Math.min(0.14, Math.max(0.006, vadNoiseFloor * (1 - alpha) + voiceAvg * alpha));
      }
      const thresh = Math.max(cfg.minVoice, vadNoiseFloor * cfg.snr);
      const isVoice = !gated && voiceAvg > thresh && voiceRatio >= cfg.minRatio && rms > 0.008;

      const vis = gated ? 0 : Math.min(1, Math.max(0, (voiceAvg - vadNoiseFloor) * 5.5));
      stage.setMicLevel(vis);
      mic.style.setProperty('--volume', vis);
      levels.shift();
      levels.push(vis);
      levels.forEach((v, i) => {
        meter.children[i].style.transform = 'scaleY(' + (0.12 + v) + ')';
      });

      const nowMs = Date.now();
      if (isVoice) {
        vadVoiceStreakMs += dtMs;
        vadLastVoiceTs = nowMs;
        if (vadVoiceStreakMs >= cfg.startMs) {
          vadSpeechSeen = true;
          if (useNeuralStt() && !recorder) beginNeuralClip();
        }
      } else {
        vadVoiceStreakMs = Math.max(0, vadVoiceStreakMs - dtMs * 1.5);
        if (useNeuralStt() && recorder && recorder.state === 'recording') {
          const silentFor = nowMs - Math.max(vadLastVoiceTs, recStartedTs);
          const clipLen = nowMs - recStartedTs;
          const silenceLimit = handsFree ? cfg.silenceMs : 1200;
          if ((vadSpeechSeen && silentFor >= silenceLimit) || clipLen >= 18000) {
            finishNeuralClip();
          }
        }
      }
      meterFrame = requestAnimationFrame(measure);
    }
    meterFrame = requestAnimationFrame(measure);
    return true;
  }
  async function startMic(continuous) {
    const hasSpeech = Boolean(window.SpeechRecognition || window.webkitSpeechRecognition);
    if (!useNeuralStt() && !hasSpeech) return toast('Speech recognition is unavailable in this browser.');
    closeMic();
    // Silence any current TTS without triggering resume loop yet
    voiceEpoch++;
    stage.stopAudio();
    speaking = false;
    micActive = true;
    handsFree = continuous;
    if (continuous) setMode('chat');
    status();
    let audioOk = false;
    try {
      audioOk = await setupAudioPipeline();
    } catch {
      toast('Microphone permission denied or unavailable.');
      closeMic();
      return;
    }
    if (!micActive || !audioOk) return;
    if (useNeuralStt()) {
      show(continuous ? 'Studio call active (WebRTC + Silero VAD)…' : 'Speak now (noise-filtered)…', 0);
      if (!continuous) beginNeuralClip();
    } else {
      show(continuous ? 'Hands-free call active (noise-gated)…' : 'Speak now…', 0);
      launchBrowserRec();
    }
    status();
  }

  const input = h('textarea', {
    rows: 2,
    'aria-label': 'Message',
    onkeydown: (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submit().catch(fail);
      }
    },
  });
  const fit = autogrow(input, 144);
  const mic = button(
    [icon('mic', 18), 'Speak'],
    () => (micActive ? (useNeuralStt() && !handsFree && recorder?.state === 'recording' ? finishNeuralClip() : closeMic()) : startMic(false)),
    'is-mic',
  );
  const send = button('', () => submit(), 'is-primary');
  const modes = row(
    button('Direct chat', () => setMode('chat')),
    button('Brain-dump', () => setMode('dump')),
  );
  function setMode(next) {
    mode = next;
    mark(modes.children[0], mode === 'chat');
    mark(modes.children[1], mode === 'dump');
    input.placeholder =
      mode === 'chat' ? 'Ask ' + avatar.name + ' anything…' : 'List your tasks, deadlines and reminders…';
    send.replaceChildren(mode === 'chat' ? 'Send' : 'Dispatch', icon('send'));
  }
  function draft(next, text) {
    open(0);
    setMode(next);
    input.value = text;
    input.focus();
    fit();
  }
  const prompts = h(
    'div.is-prompts',
    null,
    button('Morning brief', () => brief(false)),
    button('Check inbox', () => open(1, 'inbox')),
    button('Today’s agenda', () => open(1, 'agenda')),
    button('Brain-dump', () => draft('dump', input.value)),
    button('Remember fact', () => draft('chat', 'Remember that ')),
    button('Schedule meeting', () => schedule('calendar')),
  );
  const composer = h('div.is-composer', null, prompts, h('div.is-write', null, input, row(modes, mic, send)));
  const assistant = h('div.is-assistant', null, pulse, approvals, thread, composer);
  async function submit(custom, opts = {}) {
    const text = custom || input.value.trim();
    if (!text || busy || !data) return;
    const isVoice = Boolean(opts.voice || micActive);
    const isInbox = Boolean(opts.inbox || (custom && !opts.voice));
    // Pause mic during thinking so noise can NEVER bump voiceEpoch or drop Ira's answer!
    pauseCaptureForTurn();
    voiceEpoch++;
    stage.stopAudio();
    speaking = false;
    const epoch = voiceEpoch;
    busy = true;
    status();
    if (!isInbox) {
      input.value = '';
      fit();
    }
    try {
      const endpoint = isInbox ? 'chat' : handsFree ? 'chat' : mode;
      const res = await post(base + '/' + endpoint, {
        text,
        source: isVoice ? 'voice' : 'text',
        context: isInbox ? 'inbox' : undefined,
      });
      const reply = res.message?.text || res.greeting || res.reply;
      if (active && epoch === voiceEpoch && (handsFree || auto.checked || full)) speak(reply);
      else {
        if (active && epoch === voiceEpoch) show(reply);
        resumeCallAfterTurn();
      }
      await refresh();
    } catch (e) {
      if (!isInbox && !input.value) {
        input.value = text;
        fit();
      }
      resumeCallAfterTurn();
      throw e;
    } finally {
      busy = false;
      status();
    }
  }
  async function brief(aloud) {
    silence();
    const epoch = voiceEpoch;
    show('Preparing your brief…');
    const b = await get(base + '/brief');
    if (!active || epoch !== voiceEpoch) return;
    if (aloud || auto.checked) speak(b.spoken_script);
    else show(b.spoken_script, 15000);
    if (!aloud) {
      thread.append(
        card(
          title(b.greeting),
          stripEmotionTags(b.spoken_script).slice(b.greeting.length + 1),
          button('Speak', () => speak(b.spoken_script)),
        ),
      );
      thread.scrollTop = thread.scrollHeight;
    }
  }
  async function dream() {
    if (dreaming) return;
    silence();
    dreaming = true;
    status();
    try {
      const out = await post(base + '/memory/dream');
      toast(out.summary);
      await refresh();
      if (tab === 2) memory();
    } finally {
      dreaming = false;
      status();
    }
  }
  async function ring() {
    if (!confirm('Ring your connected phone and notify linked channels? Calls may incur charges.')) return;
    const out = await post(base + '/ring');
    toast(
      !out.results.length ? 'Set up a phone or notification channel first.' : out.ok ? 'Ring sent' : 'Ring failed',
    );
  }

  function renderPulse() {
    const unread = feed.inbox?.messages?.filter((m) => m.unread).length;
    const next = feed.agenda?.events?.[0];
    const stat = (label, value, fn) => button([small(label), h('strong', null, value)], fn);
    pulse.replaceChildren(
      stat('Active tasks', data.counts.active, () => open(1, 'tasks')),
      stat(
        'Up next',
        !data.channels.calendar.ok ? 'Link calendar' : next ? next.title : feed.agenda?.ok ? 'Clear' : '—',
        () => open(data.channels.calendar.ok ? 1 : 3, 'agenda'),
      ),
      stat('Recent unread', !data.channels.email.ok ? 'Link email' : feed.inbox?.ok ? unread : '—', () =>
        open(data.channels.email.ok ? 1 : 3, 'inbox'),
      ),
      stat('Approvals', data.approvals.length, () => {
        approvals.scrollTop = 0;
        approvals.querySelector('button')?.focus();
      }),
    );
  }
  function renderAssistant() {
    renderPulse();
    const key = JSON.stringify(data.approvals);
    if (approvalKey !== key) {
      approvalKey = key;
      approvals.replaceChildren(
        ...data.approvals.map((a) =>
          card(
            title('Approval needed'),
            a.summary,
            row(
              ...['Approve', 'Deny'].map((label) =>
                button(label, async () => {
                  const result = await post('/api/personal/approvals/' + a.id, { decision: label.toLowerCase() });
                  toast(result.status, { sub: result.result });
                  await refresh();
                }),
              ),
            ),
          ),
        ),
      );
    }
    const next = avatar.id + JSON.stringify(data.chat);
    if (next === chatKey) return;
    chatKey = next;
    const bottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 90;
    thread.replaceChildren();
    if (!data.chat.length) {
      const first = data.owner.name?.split(' ')[0];
      thread.append(
        h(
          'div.is-welcome',
          null,
          icon('spark', 29),
          h('h2', null, 'What’s on your mind' + (first ? ', ' + first : '') + '?'),
          small('Start with a question, or turn a list into scheduled tasks.'),
          row(
            button('Plan my day', () => brief(false)),
            button('Try a brain-dump', () =>
              draft('dump', 'Research quiet cafés nearby and remind me in 30 minutes to take a walk.'),
            ),
          ),
        ),
      );
    }
    for (const m of data.chat) {
      const user = m.role === 'user';
      thread.append(
        h(
          'div.is-message' + (user ? '.is-user' : ''),
          null,
          user ? null : iraAvatar(30),
          h(
            'div.is-bubble',
            null,
            md(m.text.replace(/\[(warm|excited|think|focused|idle|happy|curious)\]/gi, '')),
            row(
              small(date(m.ts)),
              button('Speak', () => speak(m.text)),
            ),
          ),
        ),
      );
    }
    if (bottom || busy) thread.scrollTop = thread.scrollHeight;
  }

  const agenda = h('div'),
    inbox = h('div'),
    tasks = h('div.is-list'),
    filters = row();
  const kind = select('Schedule type', [
    ['reminder', 'Reminder'],
    ['calendar', 'Event'],
  ]);
  const subject = h('input', { placeholder: 'Title', 'aria-label': 'Title', required: true });
  const when = h('input', { type: 'datetime-local', 'aria-label': 'Local date and time', required: true });
  const scheduleForm = h(
    'details',
    null,
    h('summary', null, '＋ Schedule reminder or event'),
    kind,
    subject,
    when,
    small('Uses this device’s time zone. Export an .ics file to add it to your calendar.'),
    button(
      'Schedule',
      async () => {
        if (!subject.reportValidity() || !when.reportValidity()) return;
        const run_at = new Date(when.value).getTime() / 1000;
        if (run_at <= Date.now() / 1000) return toast('Choose a future time.');
        await post(base + '/tasks', { title: subject.value, kind: kind.value, run_at });
        subject.value = when.value = '';
        scheduleForm.open = false;
        filter = 'All';
        taskKey = '';
        await refresh();
        toast('Scheduled');
      },
      'is-primary',
    ),
  );
  const today = h(
    'div.is-scroll',
    null,
    h('div.is-grid', null, card(title('Agenda'), agenda, scheduleForm), card(title('Recent inbox'), inbox)),
    row(title('Tasks & automations'), filters),
    tasks,
  );
  function schedule(type) {
    open(1, 'agenda');
    kind.value = type;
    scheduleForm.open = true;
    subject.focus();
  }
  function renderFeeds() {
    for (const [key, node, label, channel] of [
      ['agenda', agenda, 'Google Calendar', 'calendar'],
      ['inbox', inbox, 'Gmail', 'email'],
    ]) {
      const f = feed[key];
      node.replaceChildren();
      if (!data.channels[channel].ok) node.append(button('Connect ' + label + ' →', () => open(3, key)));
      else if (!f) node.append(small('Syncing…'));
      else if (!f.ok) node.append(button('Sync failed · Retry', loadFeeds));
      else if (key === 'agenda') {
        for (const e of f.events)
          node.append(
            h(
              'div.is-entry',
              null,
              e.title,
              small(date(Date.parse(e.start) / 1000) + (e.location ? ' · ' + e.location : '')),
            ),
          );
        if (!f.events.length) node.append(small('Your next seven days are clear.'));
      } else {
        for (const m of f.messages)
          node.append(h('div.is-entry', null, (m.unread ? '● ' : '') + m.subject, small(m.from + ' · ' + m.date)));
        if (!f.messages.length) node.append(small('No recent mail.'));
        else
          node.append(
            button('Summarize inbox', () => {
              open(0);
              return submit('Summarize my inbox');
            }),
          );
      }
    }
  }
  async function loadFeeds() {
    const epoch = ++feedEpoch;
    lastFeed = Date.now();
    await Promise.all(
      ['agenda', 'inbox'].map(async (key) => {
        if (!data.channels[key === 'agenda' ? 'calendar' : 'email'].ok) {
          delete feed[key];
          return;
        }
        let result;
        try {
          result = await get(base + '/' + key);
        } catch {
          result = { ok: false };
        }
        if (!active || epoch !== feedEpoch) return;
        feed[key] = result;
        renderPulse();
        renderFeeds();
      }),
    );
  }
  async function download(path) {
    const response = await fetch(path + '/ics', { headers: auth() });
    if (!response.ok) throw Error('Calendar export failed');
    const url = URL.createObjectURL(await response.blob());
    h('a', { href: url, download: 'ira.ics' }).click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function renderTasks() {
    const key = filter + JSON.stringify(data.tasks);
    if (key === taskKey) return;
    taskKey = key;
    filters.replaceChildren(
      ...['All', 'Active', 'Scheduled', 'Done'].map((label) => {
        const b = button(label, () => {
          filter = label;
          renderTasks();
        });
        mark(b, label === filter);
        return b;
      }),
    );
    tasks.replaceChildren();
    for (const t of data.tasks) {
      const running = ['running', 'queued'].includes(t.status);
      if (filter !== 'All' && !(filter === 'Active' ? running : filter.toLowerCase() === t.status)) continue;
      const path = base + '/tasks/' + t.id;
      const action = async (verb) => {
        if (verb === 'remove') {
          if (!confirm('Remove this task?')) return;
          await del(path);
        } else await post(path + '/' + verb);
        await refresh();
      };
      tasks.append(
        card(
          row(title(t.title), h('span.is-tag', null, t.kind), h('span.is-state', null, t.status)),
          small(
            [date(t.run_at), t.recur !== 'once' && t.recur, t.steps?.at(-1)?.text].filter(Boolean).join(' · '),
          ),
          t.error || null,
          t.result ? md(t.result) : t.prompt,
          row(
            t.ref_tab &&
              button('Open in ' + t.ref_tab + ' →', () =>
                t.ref_tab === 'codex' && t.ref_id ? nav.openCodex(t.ref_id) : nav.go(t.ref_tab),
              ),
            ['scheduled', 'failed', 'draft'].includes(t.status) && button('Run now', () => action('run')),
            (running || t.status === 'scheduled') && button('Cancel', () => action('cancel')),
            t.result && button('Read', () => speak(t.result)),
            button('.ics', () => download(path)),
            button('Remove', () => action('remove')),
          ),
        ),
      );
    }
    if (!tasks.children.length) tasks.append(small('No matching tasks.'));
  }

  const edits = new Map();
  const search = h('input', {
    type: 'search',
    placeholder: 'Search memory files…',
    'aria-label': 'Search memory',
  });
  function memory() {
    const m = data.memory;
    const files = h('div.is-grid');
    for (const f of m.files) {
      const editor = h('textarea', {
        rows: 8,
        value: edits.get(f.name) ?? f.content,
        'aria-label': f.name,
        oninput: () => edits.set(f.name, editor.value),
      });
      files.append(
        card(
          row(title('/memories/' + f.name), small(f.facts + ' facts')),
          editor,
          button('Save', async () => {
            await put(base + '/memory/' + encodeURIComponent(f.name), { content: editor.value });
            edits.delete(f.name);
            await refresh();
            memory();
            toast('Memory saved');
          }),
        ),
      );
    }
    search.oninput = () =>
      Array.from(files.children).forEach((node) => {
        node.hidden = !(node.textContent + node.querySelector('textarea').value)
          .toLowerCase()
          .includes(search.value.toLowerCase());
      });
    search.oninput();
    body.replaceChildren(
      h(
        'div.is-scroll',
        null,
        h(
          'div.is-summary',
          null,
          h('h2', null, 'Memory vault'),
          row(
            m.total_facts +
              ' facts · ' +
              m.pending_episodes +
              ' unconsolidated episodes · ' +
              m.dream_count +
              ' dream cycles',
            button('Dream & consolidate now', dream, 'is-primary'),
          ),
        ),
        search,
        files,
        title('Dream consolidation history'),
        m.dream_log.length
          ? m.dream_log.map((d) =>
              card(
                small(date(d.ts)),
                d.summary,
                d.changes?.map((c) => small(c)),
              ),
            )
          : small('No dreams yet.'),
      ),
    );
  }

  // Only changed fields are submitted. Password inputs never receive saved values.
  const integrations = [
    [
      'email',
      'Gmail & email',
      'Use a 16-character Google App Password or supply your mail hosts.',
      [
        ['email.user', 'Email address', 'email'],
        ['email.password', 'App password', 'password'],
        ['email.host', 'SMTP host'],
        ['email.port', 'SMTP port'],
        ['mail.imap_host', 'IMAP host'],
      ],
      'Test inbox',
    ],
    [
      'calendar',
      'Google Calendar & profile',
      'Copy the secret iCal address from Google Calendar settings.',
      [
        ['owner.name', 'Your name'],
        ['owner.email', 'Your email', 'email'],
        ['owner.tz', 'Time zone'],
        ['calendar.ics_url', 'Secret iCal URL', 'password'],
      ],
      'Test sync',
    ],
    [
      'twilio',
      'Phone calls',
      'Use Twilio for voice calls or allow @CallMeBot_txtbot for free Telegram calls.',
      [
        ['call.provider', 'Ring provider', 'provider'],
        ['call.twilio_sid', 'Twilio Account SID', 'password'],
        ['call.twilio_token', 'Auth token', 'password'],
        ['call.twilio_from', 'Twilio from number'],
        ['call.to', 'Your phone number'],
        ['call.telegram_user', 'CallMeBot @username'],
      ],
      'Check status',
    ],
    [
      'ntfy_ring',
      'Urgent phone ring',
      'Subscribe to the same private topic in the free ntfy app.',
      [
        ['ntfy.topic', 'Secret topic code', 'password'],
        ['ntfy.server', 'Server URL · optional'],
      ],
      'Test ring',
    ],
    [
      'telegram',
      'Telegram bot',
      'Create a bot with @BotFather and start a chat for two-way messages.',
      [
        ['telegram.bot_token', 'Bot token', 'password'],
        ['telegram.chat_id', 'Chat ID'],
      ],
      'Send test',
    ],
    [
      'discord',
      'Discord',
      'Create a webhook in your channel’s integrations.',
      [['hooks.discord_webhook', 'Webhook URL', 'password']],
      'Send test',
    ],
    [
      'slack',
      'Slack',
      'Paste an incoming webhook for your workspace.',
      [['hooks.slack_webhook', 'Webhook URL', 'password']],
      'Send test',
    ],
    [
      'webhook',
      'Custom automation',
      'Send a JSON text field to Zapier, n8n, Home Assistant or Shortcuts.',
      [
        ['hooks.webhook_url', 'Webhook URL', 'password'],
        ['hooks.webhook_token', 'Bearer token · optional', 'password'],
      ],
      'Send test',
    ],
  ];
  const connections = h('div.is-scroll');
  const panels = new Map();
  async function save(body) {
    await put(base + '/connectors', body);
    lastFeed = 0;
    await refresh();
    toast('Saved');
  }
  function connectionsHub() {
    const grid = h('div.is-grid');
    panels.clear();
    for (const [key, label, desc, fields, testLabel] of integrations) {
      const controls = {},
        changed = new Set(),
        badge = h('span.is-tag');
      const panel = card(row(title(label), badge), small(desc));
      panels.set(key, { panel, badge });
      grid.append(panel);
      for (const [path, label, type = 'text'] of fields) {
        const [section, field] = path.split('.');
        const val = (data.fields[section] || data[section])?.[field] || '';
        const secret = type === 'password';
        const control = (controls[path] =
          type === 'provider'
            ? select(label, [
                ['twilio', 'Twilio'],
                ['telegram', 'Telegram · CallMeBot'],
              ])
            : h('input', {
                type,
                value: secret ? '' : val,
                autocomplete: secret ? 'new-password' : 'off',
                placeholder: secret ? 'Paste to set or replace' : '',
              }));
        if (type === 'provider') control.value = val || 'twilio';
        control.setAttribute('aria-label', label);
        control.oninput = () => {
          changed.add(path);
          if (path === 'email.user' && /@gmail\.com$/i.test(control.value.trim())) {
            for (const [k, v] of Object.entries({
              'email.host': 'smtp.gmail.com',
              'email.port': '587',
              'mail.imap_host': 'imap.gmail.com',
            })) {
              if (!changed.has(k)) controls[k].value = v;
            }
          }
        };
        panel.append(
          h(
            'div.is-field',
            null,
            small(label),
            row(
              control,
              secret &&
                button('Show', (e) => {
                  control.type = control.type === 'password' ? 'text' : 'password';
                  e.currentTarget.textContent = control.type === 'password' ? 'Show' : 'Hide';
                }),
            ),
          ),
        );
      }
      const result = small('');
      panel.append(
        row(
          button(
            'Save',
            async () => {
              const payload = {};
              for (const path of changed) {
                const [section, field] = path.split('.');
                (payload[section] ||= {})[field] = controls[path].value.trim();
              }
              if (key === 'twilio') (payload.call ||= {}).provider = controls['call.provider'].value;
              await save(payload);
              for (const control of Object.values(controls))
                if (control.type === 'password' || control.autocomplete === 'new-password') {
                  control.value = '';
                  control.type = 'password';
                  control.nextElementSibling.textContent = 'Show';
                }
              changed.clear();
            },
            'is-primary',
          ),
          button(testLabel, async () => {
            if (changed.size) return toast('Save changes before testing.');
            result.textContent = 'Testing…';
            if (key === 'twilio' && data.fields.call?.provider === 'telegram') {
              result.textContent = data.channels.telegram_call.ok
                ? 'CallMeBot configured. No call placed.'
                : 'Save a Telegram username first.';
              return;
            }
            const res = await post(base + '/connectors/test', {
              channel: { email: 'gmail', ntfy_ring: 'ntfy' }[key] || key,
            });
            result.textContent = res.message;
          }),
        ),
        result,
      );
    }
    const note = h('textarea', { value: data.config.persona_note, rows: 3, 'aria-label': 'Persona instructions' });
    const rules = h('textarea', { value: data.rules, rows: 4, 'aria-label': 'Guardrail rules' });
    const dispatch = h('input', { type: 'checkbox', checked: data.config.auto_dispatch });
    const dreamAuto = h('input', { type: 'checkbox', checked: data.config.auto_dream });
    const rate = select('Speech rate', rates, () => {
      rate.dataset.edited = 'true';
    });
    rate.value = speed.value;
    const persona = card(
      title('Persona & autonomy'),
      small('Custom instructions'),
      note,
      h('label', null, dispatch, 'Auto-dispatch brain-dumps'),
      h('label', null, dreamAuto, 'Auto-dream'),
      row('Speech rate', rate),
      small(
        'Guardrail rules · preferences for the assistant. Outward actions still require approval when applicable.',
      ),
      rules,
      button(
        'Save preferences',
        () =>
          save({
            rules: rules.value,
            config: {
              persona_note: note.value,
              auto_dispatch: dispatch.checked,
              auto_dream: dreamAuto.checked,
              speech_rate: rate.dataset.edited ? rate.value : speed.value,
            },
          }),
        'is-primary',
      ),
    );
    const people = h('div.is-list');
    function contacts() {
      people.replaceChildren(
        ...data.contacts.map((c, i) =>
          row(
            c.name,
            small([c.email, c.phone, c.notes || c.note].filter(Boolean).join(' · ')),
            button('Delete', async () => {
              if (!confirm('Delete ' + c.name + '?')) return;
              await save({ contacts: data.contacts.filter((_, j) => i !== j) });
              contacts();
            }),
          ),
        ),
      );
    }
    contacts();
    const fields = ['name', 'email', 'phone', 'notes'].map((k) =>
      h('input', { placeholder: k, 'aria-label': 'Contact ' + k, name: k }),
    );
    grid.append(
      persona,
      card(
        title('VIP contacts'),
        people,
        fields,
        button('Add contact', async () => {
          const contact = Object.fromEntries(fields.map((f) => [f.name, f.value.trim()]));
          if (!contact.name) return toast('Enter a name.');
          await save({ contacts: [...data.contacts, contact] });
          fields.forEach((f) => {
            f.value = '';
          });
          contacts();
        }),
      ),
    );
    connections.replaceChildren(
      small('Blank credentials keep their saved values. Tests use saved settings.'),
      grid,
    );
    updateBadges();
  }
  function updateBadges() {
    for (const [key, { badge }] of panels) {
      const c =
        key === 'twilio' && data.fields.call?.provider === 'telegram'
          ? data.channels.telegram_call
          : data.channels[key];
      badge.textContent = (c.ok ? 'Connected' : 'Not set') + (c.hint ? ' ' + c.hint : '');
      badge.classList.toggle('is-good', c.ok);
    }
  }

  // ---- Fleet & Autonomous Spin-Up Studio (Multi-Colab + Models + Agent Configs) ----
  const studio = h('div.is-scroll.is-orchestrate');
  let orchData = null;
  let lastSpinup = null;
  let lastInvite = null;
  async function loadOrchestrate() {
    studio.replaceChildren(small('Loading pooled GPUs, fleet presets, and live crew…'));
    try {
      orchData = await get(base + '/orchestrate');
      renderOrchestrate();
    } catch (e) {
      studio.replaceChildren(card(title('Fleet & Spin-Up'), small(e.message || 'Could not load fleet status.')));
    }
  }
  function renderOrchestrate() {
    if (!orchData) return;
    const fl = orchData.fleet || {};
    const presets = fl.presets || [];
    const crew = orchData.crew || [];
    const goalIn = h('textarea', {
      rows: 2,
      placeholder: 'Tell Ira what squad or setup you want (e.g. "Spin up a CUDA kernel optimizer, profiler critic, and benchmark engineer")…',
      'aria-label': 'Agent spin-up goal',
    });
    const cbFav = h('input', { type: 'checkbox', checked: true });
    const cbWf = h('input', { type: 'checkbox', checked: true });
    const cbPreset = h('input', { type: 'checkbox', checked: false });
    const spinBtn = button('Let Ira Spin Up →', async () => {
      const g = goalIn.value.trim();
      if (!g) { goalIn.focus(); return toast('Describe the agents or setup you want Ira to spin up.'); }
      spinBtn.disabled = true;
      spinBtn.textContent = 'Spinning up…';
      try {
        lastSpinup = await post(base + '/spinup', {
          goal: g,
          save_favorites: cbFav.checked,
          create_workflow: cbWf.checked,
          apply_recommended_preset: cbPreset.checked,
        });
        toast('Ira spun up your setup!', { sub: lastSpinup.summary, tone: 'mint', timeout: 7000 });
        if (auto.checked && lastSpinup.summary) speak('[excited] ' + lastSpinup.summary);
        orchData = await get(base + '/orchestrate');
        renderOrchestrate();
      } catch (e) {
        fail(e);
      } finally {
        spinBtn.disabled = false;
        spinBtn.textContent = 'Let Ira Spin Up →';
      }
    }, 'is-primary');

    const quickGoals = [
      ['CUDA & Systems Squad', 'Spin up a CUDA kernel architect, performance profiler critic, and reproducible benchmark engineer'],
      ['ML Research Council', 'Spin up an ML literature scout, ablation experiment architect, and NeurIPS peer reviewer'],
      ['Security Red-Team', 'Spin up an adversarial red-teamer, defense hardening architect, and verification judge'],
      ['Startup GTM Arena', 'Spin up a product GTM strategist and skeptical technical investor to stress-test our launch'],
      ['Recruit Vikram + Mira', 'Recruit Vikram and Mira into my live crew'],
    ];

    const workerBtn = button(`+ Copy Colab T4 Worker (#${fl.next_box_number || 2})`, async () => {
      const origin = (location.origin || '').replace(/\/$/, '');
      lastInvite = await post(base + '/worker-cell', { kind: 'colab', origin });
      try {
        await navigator.clipboard.writeText(lastInvite.one_liner);
        toast(`Copied ${lastInvite.next_label} cell`, { sub: `Role: ${lastInvite.next_role}. Paste in Colab Account #${lastInvite.box_number} & Run.`, tone: 'mint', timeout: 7000 });
      } catch {
        toast('Worker cell ready below — select & copy', { tone: 'sun' });
      }
      renderOrchestrate();
    }, 'is-primary');

    const fleetCard = card(
      row(title('Pooled GPU Fleet'), h('span.is-tag', null, `${fl.total_gpus || 0} GPUs · ${fl.total_vram_gb || 0} GB`), workerBtn),
      h('p.is-orch-headline', null, fl.headline || 'Checking GPUs…'),
      small(fl.scaling_tip || ''),
      h('div.is-orch-chips', null, (fl.nodes || []).map((n) =>
        h('span.is-orch-chip' + (n.up ? '.up' : '.down'), null,
          `${n.label || n.id} · ${(n.gpus || []).length} GPU${(n.gpus || []).length === 1 ? '' : 's'}`),
      )),
      lastInvite
        ? h('div.is-orch-codebox', null,
            row(
              small(`Ready for ${lastInvite.next_label} (role: ${lastInvite.next_role}, silent Colab boot)`),
              lastInvite.colab_url ? h('a.is-orch-link', { href: lastInvite.colab_url, target: '_blank', rel: 'noopener' }, 'Open Worker in Colab ↗') : null,
            ),
            h('pre.mono', null, lastInvite.one_liner))
        : null,
    );

    const presetsCard = card(
      row(title('Fleet Model Default Options'), button('Open Nirmana →', () => nav.go('nirmana'))),
      presets.length
        ? h('div.is-orch-grid', null, presets.map((p) =>
            h('div.is-orch-preset', null,
              row(h('b', null, p.title), h('span.is-tag', null, p.badge || p.task)),
              small(p.why),
              button(`Apply across ${p.boxes_used} box${p.boxes_used === 1 ? '' : 'es'}`, async () => {
                const res = await post('/api/nirmana/fleet/apply', { preset_id: p.id });
                toast(`Switched fleet to ${res.applied}`, { sub: res.note, tone: 'mint', timeout: 7000 });
                orchData = await get(base + '/orchestrate');
                renderOrchestrate();
              }),
            ),
          ))
        : small('Attach a Colab T4 or Kaggle GPU box to unlock fleet model presets.'),
    );

    const spinCard = card(
      row(title('Autonomous Agent Config Spin-Up'), small(`${crew.length} live crew agent${crew.length === 1 ? '' : 's'}`)),
      goalIn,
      h('div.is-orch-chips', null, quickGoals.map(([lbl, promptText]) =>
        button(lbl, () => { goalIn.value = promptText; goalIn.focus(); }),
      )),
      row(
        h('label.is-orch-check', null, cbFav, 'Save to Fan Favourites'),
        h('label.is-orch-check', null, cbWf, 'Wire MakeYourWorkFlow play'),
        h('label.is-orch-check', null, cbPreset, 'Also apply best model preset'),
        spinBtn,
      ),
      lastSpinup
        ? h('div.is-orch-result', null,
            h('b', null, lastSpinup.summary),
            h('div.is-orch-chips', null, (lastSpinup.agents || []).map((a) =>
              h('span.is-orch-chip.up', null, `${a.name} · ${a.role} (${a.model_role})`),
            )),
            row(
              lastSpinup.workflow ? button(`Open "${lastSpinup.workflow.name}" in Nirmana →`, () => nav.go('nirmana')) : null,
              button('See live crew in Watch →', () => nav.go('watch')),
            ),
          )
        : null,
    );

    const crewCard = card(
      row(title('Live Sabha Crew'), button('Refresh', loadOrchestrate)),
      crew.length
        ? h('div.is-orch-chips', null, crew.map((a) => h('span.is-orch-chip', null, `${a.name} — ${a.role}`)))
        : small('No crew agents yet. Use Spin-Up above to create custom specialist configs!'),
    );

    studio.replaceChildren(fleetCard, spinCard, presetsCard, crewCard);
  }

  function open(i, target) {
    if (!data) return;
    tab = i;
    Array.from(navBar.children).forEach((b, j) => mark(b, j === i));
    let anchor;
    if (i === 0) {
      body.replaceChildren(assistant);
      renderAssistant();
      fit();
      thread.scrollTop = thread.scrollHeight;
    } else if (i === 1) {
      body.replaceChildren(today);
      renderFeeds();
      renderTasks();
      anchor = { agenda, inbox, tasks }[target];
    } else if (i === 2) memory();
    else if (i === 3) {
      if (!panels.size) connectionsHub();
      body.replaceChildren(connections);
      anchor = panels.get({ agenda: 'calendar', inbox: 'email' }[target] || target)?.panel;
    } else {
      body.replaceChildren(studio);
      loadOrchestrate();
    }
    if (anchor) anchor.scrollIntoView({ block: 'nearest' });
    else if (matchMedia('(max-width: 820px)').matches) workspace.scrollIntoView({ block: 'start' });
  }
  function saveConfig(patch) {
    pendingConfig++;
    configWrites = configWrites
      .then(() => put(base + '/config', patch))
      .catch(fail)
      .finally(() => {
        if (!--pendingConfig) refresh();
      });
  }
  async function refresh() {
    const seq = ++poll;
    try {
      const next = await get(base);
      if (!active || poll !== seq) return;
      const first = !data;
      data = next;
      if (first) voice.replaceChildren(...data.voices.map((v) => h('option', { value: v.id }, v.label)));
      if (!pendingConfig) {
        if (first || avatar.id !== data.config.avatar) {
          if (!first) silence();
          setCast(data.config.avatar);
          if (first) dispatchEvent(new CustomEvent('sabha-ira-avatar', { detail: { id: avatar.id } }));
        }
        voice.value = data.config.voice;
        speed.value = data.config.speech_rate === '+2%' ? '+0%' : data.config.speech_rate;
        auto.checked = data.config.voice_autoplay;
        setMode(mode);
      }
      services.replaceChildren(
        ...Object.entries({
          email: 'Gmail',
          calendar: 'Calendar',
          call: 'Phone',
          telegram: 'Telegram',
          ntfy_ring: 'ntfy',
          discord: 'Discord',
          slack: 'Slack',
        }).map(([k, label]) => {
          const b = button(label, () => open(3, k === 'call' ? 'twilio' : k));
          b.classList.toggle('is-good', data.channels[k].ok);
          b.title = label + (data.channels[k].ok ? ' connected' : ' not set');
          return b;
        }),
      );
      updateBadges();
      if (first) {
        body.replaceChildren(assistant);
        mark(navBar.children[0], true);
        fit();
      }
      if (tab === 0) renderAssistant();
      if (tab === 1) renderTasks();
      if (Date.now() - lastFeed > 90000) loadFeeds();
      status();
      if (answer) {
        answer = false;
        const task = data.tasks.find((t) => t.id === deepLink.get('task'));
        startMic(true);
        speak(task ? task.title + '. ' + task.result.slice(0, 320) : avatar.intro);
      }
    } catch (e) {
      if (!data || !(e.status >= 500)) fail(e);
    }
  }
  setCast(avatar.id);
  setMode(mode);
  status();
  body.append(small('Opening your studio…'));
  return {
    el,
    setActive(on) {
      active = on;
      stage.setActive(on);
      clearInterval(timer);
      if (on) {
        if (data && tab !== 0) open(0);
        lastFeed = 0;
        refresh();
        timer = setInterval(refresh, 5000);
      } else {
        exitFull();
        poll++;
        feedEpoch++;
        closeMic();
        silence();
      }
    },
    toTop() {
      if (tab !== 0) open(0);
      el.scrollTop = 0;
      thread.scrollTop = 0;
    },
  };
}
