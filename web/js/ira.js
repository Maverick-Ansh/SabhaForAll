// Ira — Personal Executive Agent tab:
// Box-free Pixar-3D living avatar, real neural TTS (edge-tts -> Web Audio lip-sync + live emotion shifts),
// auto-greet on visit, voice brain-dump dispatcher, Anthropic-style /memories + Dreaming, & crisp phone UX.
import { h, clear, icon } from './dom.js';
import { get, post, api, del, getToken } from './api.js';
import { toast } from './notify.js';
import { md } from './md.js';
import { nav } from './nav.js';
import { iraAvatar, createIraStage, detectEmotion, stripEmotionTags, AVATAR_LIST, savedAvatarId } from './ira_avatar.js';

const SAMPLES = [
  {
    label: 'Multi-task brain-dump',
    text: 'Study paper 2309.06180, find top 3 South Indian restaurants near Indiranagar for dinner, and remind me in 20 minutes to stretch.',
  },
  {
    label: 'House hunt + schedule',
    text: 'Find 2BHK apartments near Indiranagar under 45k per month and schedule a calendar reminder tomorrow at 10am to call brokers.',
  },
  {
    label: 'Teach Ira memory',
    text: 'Remember that I live in Bengaluru near Indiranagar, my monthly apartment budget is 45k, and I prefer concise bullet summaries.',
  },
];

const DEFAULT_VOICES = [
  { id: 'en-US-AvaMultilingualNeural', label: 'Ava · Warm & Natural' },
  { id: 'en-IN-NeerjaExpressiveNeural', label: 'Neerja · Indian Expressive' },
  { id: 'en-US-EmmaMultilingualNeural', label: 'Emma · Bright & Conversational' },
  { id: 'en-US-AriaNeural', label: 'Aria · Crisp & Energetic' },
  { id: 'en-GB-SoniaNeural', label: 'Sonia · Warm British' },
  { id: 'en-US-AnaNeural', label: 'Ana · Playful & Sweet' },
  { id: 'en-AU-NatashaNeural', label: 'Natasha · Breezy Aussie' },
  { id: 'en-US-MichelleNeural', label: 'Michelle · Calm & Soothing' },
  { id: 'en-GB-LibbyNeural', label: 'Libby · Cheerful British' },
];

const EMO_LABELS = {
  idle: '',
  warm: 'Warm',
  excited: 'Excited',
  think: 'Curious',
  focused: 'Focused',
};

function pickFemaleVoice() {
  try {
    const voices = window.speechSynthesis ? window.speechSynthesis.getVoices() : [];
    if (!voices.length) return null;
    const pref = [/Ava|Jenny|Aria|Zira|Samantha|Google UK English Female|Google US English|Neerja|Raveena|Victoria|Karen/i, /en-IN/i, /en-/i];
    for (const rx of pref) {
      const hit = voices.find((v) => rx.test(v.name) || rx.test(v.lang));
      if (hit) return hit;
    }
    return voices[0];
  } catch { return null; }
}

function fmtTime(ts) {
  if (!ts) return '';
  try {
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + ' · ' + d.toLocaleDateString([], { month: 'short', day: 'numeric' });
  } catch { return ''; }
}

export function createIra() {
  const el = h('section.view.ira-view');
  let active = false;
  let subtab = 'queue'; // 'queue' | 'memory' | 'channels'
  let compMode = 'dump'; // 'dump' | 'chat'
  let voiceAuto = true; // Auto-talk ON by default so Ira speaks whenever she answers!
  let handsFree = false;
  let busy = false;
  let data = null;
  let timer = null;
  let recog = null;
  let listening = false;
  let speakingNow = false;
  let greetedOnce = false;
  let pendingVoiceBrief = new URLSearchParams(location.search).get('voice') === '1';
  let selectedAvatar = savedAvatarId();
  let selectedVoice = (AVATAR_LIST.find((a) => a.id === selectedAvatar) || AVATAR_LIST[0]).voice;
  let captionTimer = 0;

  const page = h('div.ira-page');
  el.appendChild(page);

  const heroName = h('span', null, (AVATAR_LIST.find((a) => a.id === selectedAvatar) || AVATAR_LIST[0]).name);
  const moodPill = h('span.ira-mood-pill', null, 'Ready');
  const emoPill = h('span.ira-emo-pill', { hidden: true }, '');
  const captionEl = h('div.ira-caption');
  const heroSub = h('p.ira-hero-sub', null, 'Your personal executive agent — speak a chunk of tasks, let her schedule & run them.');

  function showCaption(text, ms = 6000) {
    const clean = stripEmotionTags(text).replace(/[#*_`>\[\]]+/g, '').replace(/\s+/g, ' ').trim();
    captionEl.textContent = clean.length > 210 ? clean.slice(0, 207) + '…' : clean;
    clearTimeout(captionTimer);
    if (ms > 0) {
      captionTimer = setTimeout(() => { if (!speakingNow) captionEl.textContent = ''; }, ms);
    }
  }

  // Floating Box-Free Pixar-3D Living Stage with 7 emotion expressions
  const stage = createIraStage({
    onCaption: (txt, ms) => showCaption(txt, ms),
    onEmotion: (emo) => {
      const lbl = EMO_LABELS[emo] || '';
      emoPill.textContent = lbl;
      emoPill.hidden = !lbl;
    },
    getContextQuip: () => {
      if (!data) return null;
      const c = data.counts || {};
      const m = data.memory || {};
      if (c.running) return { text: `Working on ${c.running} task${c.running > 1 ? 's' : ''} right now — I'll ping you when done!`, emo: 'focused' };
      if (c.scheduled) return { text: `${c.scheduled} scheduled item${c.scheduled > 1 ? 's' : ''} on our radar today!`, emo: 'warm' };
      if (m.pending_episodes >= 3) return { text: `I have ${m.pending_episodes} fresh notes — tap Dream so I refine my memory!`, emo: 'think' };
      return null;
    },
    onPoke: () => {
      const lines = [
        'Hey! Ready whenever you are — drop a voice brain-dump!',
        'Awesome, I am listening! Tell me everything on your plate today.',
        'Hmm, want me to scout a repo, a paper, or dinner spots?',
      ];
      const msg = lines[Math.floor(Math.random() * lines.length)];
      if (voiceAuto) speakWithIra(msg);
      return msg;
    },
  });

  // Real neural TTS (/api/ira/speak sync:true -> WordBoundary visemes + hardware AudioContext clock + AbortController)
  let speakEpoch = 0;
  let speakAbort = null;

  async function speakWithIra(rawText) {
    const raw = String(rawText || '').trim();
    const clean = stripEmotionTags(raw).replace(/[#*_`>\[\]]+/g, '').replace(/https?:\/\/\S+/g, '').replace(/\s+/g, ' ').trim().slice(0, 700);
    if (!clean) return;

    // Immediately cancel any previous in-flight TTS fetch or active audio (0ms voice-switch cutover!)
    const myEpoch = ++speakEpoch;
    if (speakAbort) {
      try { speakAbort.abort(); } catch { /* ignore */ }
      speakAbort = null;
    }
    stage.stopAudio();
    showCaption(clean, Math.max(5500, clean.length * 68));

    if (!voiceAuto) {
      stage.sayCaption(clean, detectEmotion(clean), 5000, true);
      return;
    }

    speakingNow = true;
    setMood('speaking');
    const ctrl = new AbortController();
    speakAbort = ctrl;

    try {
      const headers = { 'Content-Type': 'application/json', Accept: 'application/json' };
      const tok = getToken();
      if (tok) headers.Authorization = `Bearer ${tok}`;
      const res = await fetch('/api/ira/speak', {
        method: 'POST',
        headers,
        signal: ctrl.signal,
        body: JSON.stringify({ text: raw, voice: selectedVoice, sync: true }),
      });
      if (myEpoch !== speakEpoch) return; // superseded by newer voice/avatar/message!
      if (res.ok) {
        const payload = await res.json();
        if (myEpoch !== speakEpoch) return;
        if (payload && payload.audio_b64) {
          const played = await stage.playSyncPayload(payload, () => {
            if (myEpoch !== speakEpoch) return;
            speakingNow = false;
            if (active && !busy && !listening) setMood('idle');
            if (handsFree && active && !listening) setTimeout(() => { if (handsFree && active && !listening) startMic(); }, 420);
          });
          if (played) return;
        }
      }
    } catch (e) {
      if (e && e.name === 'AbortError') return;
    }
    if (myEpoch !== speakEpoch) return;

    // Graceful browser SpeechSynthesis fallback (only when box edge-tts is offline)
    try {
      if (!window.speechSynthesis) {
        speakingNow = false;
        setMood('idle');
        return;
      }
      window.speechSynthesis.cancel();
      stage.startBrowserSpeech(raw);
      const u = new SpeechSynthesisUtterance(clean);
      const v = pickFemaleVoice();
      if (v) u.voice = v;
      u.rate = 1.03;
      u.pitch = 1.06;
      u.onboundary = (ev) => {
        if (myEpoch !== speakEpoch) return;
        const word = clean.slice(ev.charIndex || 0).split(/\s+/)[0] || '';
        stage.pulseBrowserWord(word);
      };
      const finish = () => {
        if (myEpoch !== speakEpoch) return;
        speakingNow = false;
        stage.clearBrowserSpeech();
        if (active && !busy && !listening) setMood('idle');
        if (handsFree && active && !listening) setTimeout(() => { if (handsFree && active && !listening) startMic(); }, 420);
      };
      u.onend = finish;
      u.onerror = finish;
      window.speechSynthesis.speak(u);
    } catch {
      speakingNow = false;
      stage.clearBrowserSpeech();
      setMood('idle');
    }
  }

  // Hero controls
  const voiceToggleBtn = h('button.btn.sm.brand', { onclick: toggleVoiceAuto, title: 'Toggle Ira speaking her answers aloud' }, '🔊 Voice ON');
  const voiceSel = h('select.ira-voice-sel', {
    'aria-label': 'Ira neural voice',
    onchange: async () => {
      selectedVoice = voiceSel.value;
      // Immediately cancel any previous voice & play crisp sample in the newly picked voice!
      speakEpoch++;
      if (speakAbort) { try { speakAbort.abort(); } catch { /* ignore */ } speakAbort = null; }
      stage.stopAudio();
      try { await api('PUT', '/api/ira/config', { voice: selectedVoice }); } catch { /* ignore */ }
      speakWithIra('[warm] Hey! Switched my voice right away. [excited] How smooth does my lip sync look now?');
    },
  }, ...DEFAULT_VOICES.map((v) => h('option', { value: v.id }, v.label)));
  const callBtn = h('button.btn.sm.ghost', { onclick: toggleHandsFree }, icon('mic', 14), h('span', null, 'Hands-Free'));
  const dreamBtn = h('button.btn.sm.ghost', { onclick: triggerDream }, '✨ Dream');
  const ringBtn = h('button.btn.sm.ghost', { onclick: testRing }, '🔔 Ring');

  // Companion Avatar Picker Row (Ira · Aria · Diya · Chloe · Sora)
  const castBtns = {};
  const castRow = h('div.ira-cast', null,
    ...AVATAR_LIST.map((av) => {
      const b = h('button.ira-cast-btn' + (av.id === selectedAvatar ? '.on' : ''), {
        title: `${av.name} · ${av.role}`,
        onclick: () => switchAvatar(av.id, true),
      }, iraAvatar(22, 'idle', av.id), h('span', null, av.name));
      castBtns[av.id] = b;
      return b;
    }));

  async function switchAvatar(id, announce = false) {
    const meta = AVATAR_LIST.find((a) => a.id === id) || AVATAR_LIST[0];
    selectedAvatar = meta.id;
    selectedVoice = meta.voice;
    heroName.textContent = meta.name;
    voiceSel.value = selectedVoice;
    stage.setAvatar(meta.id);
    for (const [k, b] of Object.entries(castBtns)) b.classList.toggle('on', k === meta.id);
    if (announce) {
      try { await api('PUT', '/api/ira/config', { avatar: meta.id, voice: meta.voice }); } catch { /* ignore */ }
      speakWithIra(meta.intro);
      renderBody();
    }
  }

  const hero = h('div.ira-hero', null,
    h('div.ira-hero-left', null,
      stage.el,
      h('div.ira-hero-meta', null,
        h('h1', null, heroName, moodPill, emoPill),
        captionEl,
        heroSub,
        castRow)),
    h('div.ira-hero-actions', null, voiceToggleBtn, voiceSel, callBtn, dreamBtn, ringBtn));
  stage.attachParallax(hero);

  // Composer
  const modeDumpBtn = h('button.on', { onclick: () => setCompMode('dump') }, '⚡ Brain-Dump → Tasks');
  const modeChatBtn = h('button', { onclick: () => setCompMode('chat') }, '💬 Chat with Ira');
  const input = h('textarea.ira-textarea', {
    placeholder: 'Speak or drop a whole chunk of work… e.g. "Analyze Maverick-Ansh/sabha, read paper 2309.06180, find 2BHK homes near Indiranagar under 45k, and remind me at 8pm"',
    onkeydown: (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submit(); }
    },
  });
  const micBtn = h('button.btn.sm.ghost.ira-mic-btn', { onclick: toggleMic, title: 'Speak to Ira' }, icon('mic', 15), h('span', null, 'Speak'));
  const sendBtn = h('button.btn.sm.brand', { onclick: submit }, 'Dispatch to Ira');

  const quickChips = h('div.ira-quick-chips', null,
    ...SAMPLES.map((s) => h('button.ira-qchip', {
      onclick: () => { input.value = s.text; input.focus(); },
    }, s.label)));

  const composer = h('div.ira-composer', null,
    h('div.ira-comp-top', null,
      h('div.ira-mode-pills', null, modeDumpBtn, modeChatBtn),
      h('span.ira-status', null, 'Ctrl+Enter to send · Ira speaks & shifts emotions live')),
    input,
    h('div.ira-comp-foot', null,
      quickChips,
      h('div.ira-comp-btns', null, micBtn, sendBtn)));

  // Subtabs
  const stQueue = h('button.on', { onclick: () => setSub('queue') }, 'Queue & Schedule');
  const stMem = h('button', { onclick: () => setSub('memory') }, 'Memory & Dreaming');
  const stChan = h('button', { onclick: () => setSub('channels') }, 'Channels & Phone');
  const subtabs = h('div.ira-subtabs', null, stQueue, stMem, stChan);

  const body = h('div.ira-body');
  page.append(hero, composer, subtabs, body);

  function setMood(m) {
    stage.setState(m);
    const map = { idle: 'Ready', listening: 'Listening…', thinking: 'Thinking…', speaking: 'Speaking…', dreaming: 'Dreaming…' };
    moodPill.textContent = map[m] || 'Ready';
  }

  function setCompMode(m) {
    compMode = m;
    modeDumpBtn.classList.toggle('on', m === 'dump');
    modeChatBtn.classList.toggle('on', m === 'chat');
    sendBtn.textContent = m === 'dump' ? 'Dispatch to Ira' : 'Send to Ira';
    input.placeholder = m === 'dump'
      ? 'Speak or drop a whole chunk of work… Ira splits it, schedules times, and spins up Code/Study/Research/Scout agents.'
      : 'Talk directly to Ira — ask about your schedule, say "remember that…", or brainstorm.';
  }

  function setSub(s) {
    subtab = s;
    stQueue.classList.toggle('on', s === 'queue');
    stMem.classList.toggle('on', s === 'memory');
    stChan.classList.toggle('on', s === 'channels');
    renderBody();
  }

  function toggleVoiceAuto() {
    voiceAuto = !voiceAuto;
    voiceToggleBtn.textContent = voiceAuto ? '🔊 Voice ON' : '🔇 Muted';
    voiceToggleBtn.classList.toggle('brand', voiceAuto);
    voiceToggleBtn.classList.toggle('ghost', !voiceAuto);
    if (!voiceAuto) {
      stage.stopAudio();
      speakingNow = false;
      if (!busy && !listening) setMood('idle');
    }
  }

  function toggleHandsFree() {
    handsFree = !handsFree;
    callBtn.classList.toggle('brand', handsFree);
    callBtn.classList.toggle('ghost', !handsFree);
    callBtn.querySelector('span').textContent = handsFree ? 'Hands-Free ON' : 'Hands-Free';
    if (handsFree) {
      if (!voiceAuto) toggleVoiceAuto();
      toast('Hands-Free Voice Call active — speak anytime', { tone: 'mint', timeout: 2600 });
      if (!listening) startMic();
    } else {
      stopMic();
      stage.stopAudio();
    }
  }

  function toggleMic() {
    if (listening) stopMic();
    else startMic();
  }

  function startMic() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) {
      toast('Browser speech recognition unavailable — type your brain-dump instead', { tone: 'sun' });
      return;
    }
    try {
      stage.stopAudio();
      recog = new SR();
      recog.lang = 'en-IN';
      recog.continuous = false;
      recog.interimResults = true;
      listening = true;
      micBtn.classList.add('live');
      micBtn.querySelector('span').textContent = 'Listening…';
      setMood('listening');
      let finalText = '';
      recog.onresult = (ev) => {
        let interim = '';
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          const t = ev.results[i][0].transcript;
          if (ev.results[i].isFinal) finalText += t + ' ';
          else interim += t;
        }
        input.value = (finalText + interim).trim();
      };
      recog.onerror = () => stopMic();
      recog.onend = () => {
        const heard = input.value.trim();
        stopMic();
        if (heard && (handsFree || finalText.trim())) submit();
      };
      recog.start();
    } catch {
      stopMic();
    }
  }

  function stopMic() {
    listening = false;
    micBtn.classList.remove('live');
    micBtn.querySelector('span').textContent = 'Speak';
    if (!busy && !speakingNow) setMood('idle');
    try { recog && recog.stop(); } catch { /* ignore */ }
    recog = null;
  }

  async function submit() {
    const text = input.value.trim();
    if (!text || busy) return;
    busy = true;
    sendBtn.disabled = true;
    setMood('thinking');
    try {
      if (compMode === 'dump') {
        const res = await post('/api/ira/dump', { text, source: handsFree ? 'voice' : 'text' });
        input.value = '';
        toast(`Ira queued ${(res.tasks || []).length} task(s)`, { tone: 'mint', timeout: 3000 });
        if (res.greeting) speakWithIra(res.greeting);
      } else {
        const res = await post('/api/ira/chat', { text });
        input.value = '';
        if (res.message && res.message.text) speakWithIra(res.message.text);
      }
      await refresh();
    } catch (e) {
      toast('Ira could not process that', { sub: e.message, tone: 'coral' });
    } finally {
      busy = false;
      sendBtn.disabled = false;
      if (stage.getState() === 'thinking' && !speakingNow) setMood('idle');
    }
  }

  async function triggerDream() {
    dreamBtn.disabled = true;
    setMood('dreaming');
    showCaption('Dreaming… reviewing recent episodes and refining your personal memory.', 6000);
    try {
      const r = await post('/api/ira/memory/dream', {});
      toast('Ira finished dreaming', { sub: r.summary || 'Memory refined', tone: 'mint', timeout: 4000 });
      if (r.summary) speakWithIra(r.summary);
      await refresh();
    } catch (e) {
      toast('Dream cycle failed', { sub: e.message, tone: 'coral' });
    } finally {
      dreamBtn.disabled = false;
      if (!speakingNow) setMood('idle');
    }
  }

  async function testRing() {
    ringBtn.disabled = true;
    try {
      const r = await post('/api/ira/ring', {
        title: 'Ira is ringing you from Sabha',
        body: 'Tap to open Ira in Voice Call mode and hear your latest updates.',
      });
      const hits = (r.results || []).filter((x) => x.ok).map((x) => x.channel);
      if (hits.length) {
        toast('Phone pinged via ' + hits.join(', '), { tone: 'mint', timeout: 3500 });
      } else {
        toast('No phone channel configured yet', { sub: 'Paste your free ntfy topic or Telegram token in Channels & Phone below.', tone: 'sun', timeout: 4500 });
        setSub('channels');
      }
    } catch (e) {
      toast('Ring failed', { sub: e.message, tone: 'coral' });
    } finally {
      ringBtn.disabled = false;
    }
  }

  function greetOnFirstVisit() {
    if (greetedOnce || !active || !data) return;
    greetedOnce = true;
    const ownerName = (data.owner && data.owner.name) || '';
    const c = data.counts || {};
    const hr = new Date().getHours();
    const tod = hr < 12 ? 'Good morning' : hr < 17 ? 'Good afternoon' : 'Good evening';
    const who = ownerName ? ` ${ownerName}` : '';
    const taskPart = c.active
      ? ` You've got ${c.active} active task${c.active > 1 ? 's' : ''} rolling right now.`
      : ' Drop a voice brain-dump or tell me what we should tackle today!';
    const greeting = `[warm] ${tod}${who}! I'm ${heroName.textContent}. [excited]${taskPart}`;
    speakWithIra(greeting);
  }

  async function refresh() {
    try {
      data = await get('/api/ira');
      if (!active) return;
      if (data.config && data.config.avatar && data.config.avatar !== selectedAvatar) {
        switchAvatar(data.config.avatar, false);
      }
      if (data.config && data.config.voice && voiceSel.value !== data.config.voice) {
        selectedVoice = data.config.voice;
        voiceSel.value = selectedVoice;
      }
      if (!busy && !listening && !speakingNow) setMood(data.mood || 'idle');
      const c = data.counts || {};
      const m = data.memory || {};
      const chanOn = Object.values(data.channels || {}).filter((x) => x.ok).length;
      heroSub.textContent = `${c.active || 0} active · ${c.done || 0} completed · ${m.total_facts || 0} memory facts · ${chanOn} channel(s) connected`;
      stQueue.textContent = `Queue & Schedule (${(data.tasks || []).length})`;
      stMem.textContent = `Memory & Dreaming (${m.total_facts || 0})`;
      stChan.textContent = `Channels & Phone (${chanOn})`;
      renderBody();

      if (pendingVoiceBrief) {
        pendingVoiceBrief = false;
        greetedOnce = true;
        const params = new URLSearchParams(location.search);
        const tid = params.get('task');
        const t = tid && (data.tasks || []).find((x) => x.id === tid);
        const spoken = t ? `Hey! I finished ${t.title}. ${String(t.result || '').slice(0, 260)}` : 'Hey, Ira here! What can I take off your plate?';
        speakWithIra(spoken);
        if (!handsFree) toggleHandsFree();
      } else if (!greetedOnce) {
        greetOnFirstVisit();
      }
    } catch { /* ignore transient poll errors */ }
  }

  function renderBody() {
    clear(body);
    if (!data) {
      body.appendChild(h('div.ira-empty', null, 'Waking Ira up…'));
      return;
    }
    if (subtab === 'queue') renderQueue();
    else if (subtab === 'memory') renderMemory();
    else renderChannels();
  }

  function renderQueue() {
    const left = h('div.ira-col');
    const right = h('div.ira-col');
    body.appendChild(h('div.ira-grid', null, left, right));

    const approvals = data.approvals || [];
    if (approvals.length) {
      left.appendChild(h('h4.ira-sec-h', null, `Waiting for your approval (${approvals.length})`));
      for (const a of approvals) {
        left.appendChild(h('div.ira-task.running', null,
          h('div.ira-task-top', null,
            h('div.ira-task-title', null, a.summary || a.tool),
            h('span.ira-kind', null, a.tool)),
          h('div.ira-task-actions', null,
            h('button.btn.sm.brand', { onclick: async () => { await post(`/api/personal/approvals/${a.id}`, { decision: 'approve' }); toast('Approved', { tone: 'mint' }); refresh(); } }, 'Approve'),
            h('button.btn.sm.ghost', { onclick: async () => { await post(`/api/personal/approvals/${a.id}`, { decision: 'deny' }); toast('Denied', { tone: 'sun' }); refresh(); } }, 'Deny'))));
      }
    }

    left.appendChild(h('h4.ira-sec-h', null, 'Dispatched & Scheduled Tasks'));
    const tasks = data.tasks || [];
    if (!tasks.length) {
      left.appendChild(h('div.ira-empty', null, 'No tasks queued yet — tap a sample chip above or speak a brain-dump to Ira!'));
    } else {
      for (const t of tasks) {
        const resEl = t.result ? h('div.ira-task-result') : null;
        if (resEl) resEl.innerHTML = md(t.result);
        const lastStep = (t.steps || []).slice(-1)[0];
        const acts = h('div.ira-task-actions');
        if (t.ref_tab) {
          acts.appendChild(h('button.btn.sm.brand', {
            onclick: () => {
              if (t.ref_tab === 'codex' && t.ref_id && nav.openCodex) nav.openCodex(t.ref_id);
              else nav.go && nav.go(t.ref_tab);
            },
          }, `Open in ${t.ref_tab === 'codex' ? 'Code' : t.ref_tab === 'council' ? 'Council' : t.ref_tab[0].toUpperCase() + t.ref_tab.slice(1)} →`));
        }
        if (t.status === 'scheduled' || t.status === 'failed' || t.status === 'draft') {
          acts.appendChild(h('button.btn.sm.ghost', { onclick: async () => { await post(`/api/ira/tasks/${t.id}/run`, {}); refresh(); } }, 'Run now'));
        }
        if (t.status === 'running' || t.status === 'queued' || t.status === 'scheduled') {
          acts.appendChild(h('button.btn.sm.ghost', { onclick: async () => { await post(`/api/ira/tasks/${t.id}/cancel`, {}); refresh(); } }, 'Cancel'));
        }
        if (t.result) {
          acts.appendChild(h('button.btn.sm.ghost', { onclick: () => speakWithIra(`${t.title}. ${t.result}`) }, '🔊 Read'));
        }
        acts.appendChild(h('a.btn.sm.ghost', { href: `/api/ira/tasks/${t.id}/ics`, download: `ira-${t.id}.ics` }, '📅 .ics'));
        acts.appendChild(h('button.btn.sm.ghost', { onclick: async () => { await del(`/api/ira/tasks/${t.id}`); refresh(); } }, 'Remove'));

        left.appendChild(h(`div.ira-task.${t.status}`, null,
          h('div.ira-task-top', null,
            h('div.ira-task-title', null, t.title),
            h('div.ira-task-badges', null,
              h(`span.ira-kind.ira-kind-${t.kind}`, null, t.kind),
              t.recur && t.recur !== 'once' ? h('span.ira-kind', null, t.recur) : null,
              h('span.ira-status', null, `${t.status}${t.run_at ? ' · ' + fmtTime(t.run_at) : ''}`))),
          h('div.ira-task-prompt', null, t.prompt),
          lastStep && t.status === 'running' ? h('div.ira-status', null, `↳ ${lastStep.text}`) : null,
          t.error ? h('div.ira-status', { style: 'color:#f87171' }, `Error: ${t.error}`) : null,
          resEl,
          acts));
      }
    }

    right.appendChild(h('h4.ira-sec-h', null, 'Ira Stream'));
    const chatCard = h('div.ira-chat-card');
    const msgs = data.chat || [];
    if (!msgs.length) {
      chatCard.appendChild(h('div.ira-empty', null, 'Say hi or speak a list of tasks — Ira keeps your thread & refines her memory as you work together.'));
    } else {
      for (const m of msgs.slice(-20)) {
        const bub = h('div.ira-msg-bub');
        bub.innerHTML = md(stripEmotionTags(m.text || ''));
        if (m.role === 'ira' && m.text) {
          bub.appendChild(h('button.ira-msg-say', {
            title: 'Speak aloud with live emotions',
            onclick: () => speakWithIra(m.text),
          }, '🔊 Speak'));
        }
        chatCard.appendChild(h(`div.ira-msg.${m.role}`, null,
          m.role === 'ira' ? iraAvatar(28, 'idle', selectedAvatar) : null,
          bub));
      }
    }
    right.appendChild(chatCard);
  }

  function renderMemory() {
    const mem = data.memory || {};
    body.appendChild(h('div.ira-dream-log', null,
      h('div.ira-mem-head', null,
        h('div', null,
          h('b', null, 'Anthropic-Style Self-Refining Memory (/memories/*.md)'),
          h('div.ira-status', null, `${mem.total_facts || 0} facts · ${mem.pending_episodes || 0} unconsolidated episode(s) · ${mem.dream_count || 0} dream cycle(s)`)),
        h('button.btn.sm.brand', { onclick: triggerDream }, '✨ Dream & Consolidate Now'))));

    const grid = h('div.ira-mem-grid', { style: 'margin-top:14px' });
    for (const f of (mem.files || [])) {
      const ta = h('textarea', { value: f.content });
      ta.value = f.content;
      grid.appendChild(h('div.ira-mem-card', null,
        h('div.ira-mem-head', null,
          h('div', null, h('b', null, f.title), h('span.ira-status', null, ` · ${f.name} (${f.facts})`)),
          h('button.btn.sm.brand', {
            onclick: async () => {
              await api('PUT', `/api/ira/memory/${encodeURIComponent(f.name)}`, { content: ta.value });
              toast(`Saved ${f.name}`, { tone: 'mint', timeout: 2200 });
              refresh();
            },
          }, 'Save')),
        ta));
    }
    body.appendChild(grid);

    const logs = mem.dream_log || [];
    if (logs.length) {
      const logBox = h('div.ira-dream-log', { style: 'margin-top:14px' },
        h('h4.ira-sec-h', null, 'Recent Dream Consolidation Log'));
      for (const l of logs.slice(0, 8)) {
        logBox.appendChild(h('div.ira-dream-row', null,
          h('div', null, h('b', null, l.summary || 'Consolidated memory'), h('span.ira-status', null, ` · ${fmtTime(l.ts)}`)),
          (l.changes || []).length ? h('div.ira-status', { style: 'margin-top:4px;white-space:pre-wrap' }, l.changes.join('\n')) : null));
      }
      body.appendChild(logBox);
    }
  }

  function renderChannels() {
    const ch = data.channels || {};
    const owner = data.owner || {};
    const cfg = data.config || {};
    const grid = h('div.ira-chan-grid');

    // 1. Zero-Cost ntfy Urgent Phone Ring
    const ntfyIn = h('input.input', { type: 'text', placeholder: 'Paste secret topic, e.g. sabha-ira-ansh99', autocomplete: 'off' });
    grid.appendChild(h('div.ira-chan-card', null,
      h('h3', null, '🔔 Urgent Phone Ring (ntfy.sh)', h('span.ira-free-tag', null, ch.ntfy_ring && ch.ntfy_ring.ok ? 'ON · $0' : 'FREE · $0')),
      h('div.ira-status', null, '1. Install the free ntfy app on your phone & subscribe to any private topic name. 2. Paste that exact topic below. Priority-5 ring opens Ira in Voice Call!'),
      h('div.ira-chan-row', null, h('label', null, 'Paste your secret ntfy topic code'), ntfyIn),
      h('div.ira-task-actions', null,
        h('button.btn.sm.brand', {
          onclick: async () => {
            if (!ntfyIn.value.trim()) { toast('Paste a topic name first', { tone: 'sun' }); return; }
            await api('PUT', '/api/notify', { channels: { ntfy: { topic: ntfyIn.value.trim(), level: 'all' } } });
            toast('ntfy Urgent Ring saved', { tone: 'mint' });
            refresh();
          },
        }, 'Save ntfy'),
        h('button.btn.sm.ghost', { onclick: testRing }, 'Test Ring'))));

    // 2. Telegram 2-Way + Free CallMeBot Voice Call
    const tgTok = h('input.input', { type: 'password', placeholder: 'Paste Bot Token from @BotFather', autocomplete: 'off' });
    const tgChat = h('input.input', { type: 'text', placeholder: 'Paste Chat ID (numbers)', autocomplete: 'off' });
    const tgUser = h('input.input', { type: 'text', placeholder: 'Paste @username for free CallMeBot voice call', autocomplete: 'off' });
    grid.appendChild(h('div.ira-chan-card', null,
      h('h3', null, '✈️ Telegram 2-Way & Free Call', h('span.ira-free-tag', null, ch.telegram && ch.telegram.ok ? 'ON · $0' : 'FREE · $0')),
      h('div.ira-status', null, 'Text or send voice notes to Ira on Telegram. Add @username (authorize @CallMeBot_txtbot once) for free Telegram voice calls.'),
      h('div.ira-chan-row', null,
        h('label', null, 'Bot Token (@BotFather)'), tgTok,
        h('label', null, 'Your Chat ID'), tgChat,
        h('label', null, 'Telegram @username (Free Voice Call)'), tgUser),
      h('div.ira-task-actions', null,
        h('button.btn.sm.brand', {
          onclick: async () => {
            const channels = {};
            if (tgTok.value.trim() || tgChat.value.trim()) {
              channels.telegram = { bot_token: tgTok.value.trim(), chat_id: tgChat.value.trim(), level: 'all' };
            }
            if (tgUser.value.trim()) {
              channels.call = { provider: 'telegram', telegram_user: tgUser.value.trim(), level: 'important' };
            }
            await api('PUT', '/api/notify', { channels });
            toast('Telegram channels saved', { tone: 'mint' });
            refresh();
          },
        }, 'Save Telegram'))));

    // 3. Discord Webhook (Free)
    const discIn = h('input.input', { type: 'text', placeholder: cfg.discord_webhook === '(set)' ? '(saved — paste new URL to replace)' : 'Paste https://discord.com/api/webhooks/…', autocomplete: 'off' });
    grid.appendChild(h('div.ira-chan-card', null,
      h('h3', null, '💬 Discord Webhook', h('span.ira-free-tag', null, ch.discord && ch.discord.ok ? 'ON · $0' : 'FREE · $0')),
      h('div.ira-status', null, 'Drop Ira summaries and clickable Voice Call links straight into your private Discord server.'),
      h('div.ira-chan-row', null, h('label', null, 'Paste Discord Webhook URL'), discIn),
      h('div.ira-task-actions', null,
        h('button.btn.sm.brand', {
          onclick: async () => {
            await api('PUT', '/api/ira/config', { discord_webhook: discIn.value.trim() });
            toast('Discord webhook saved', { tone: 'mint' });
            refresh();
          },
        }, 'Save Discord'))));

    // 4. Owner Profile & Google Calendar iCal
    const oName = h('input.input', { type: 'text', placeholder: 'Your name (so Ira greets you!)', value: owner.name || '' });
    const oEmail = h('input.input', { type: 'email', placeholder: 'Your email', value: owner.email || '' });
    const oTz = h('input.input', { type: 'text', placeholder: 'Timezone (e.g. Asia/Kolkata)', value: owner.tz || 'Asia/Kolkata' });
    const icsUrl = h('input.input', { type: 'text', placeholder: ch.calendar && ch.calendar.ok ? '(iCal linked — paste to replace)' : 'Paste Google Calendar Secret iCal URL', autocomplete: 'off' });
    grid.appendChild(h('div.ira-chan-card', null,
      h('h3', null, '📅 You & Calendar', h('span.ira-free-tag', null, ch.calendar && ch.calendar.ok ? 'LINKED' : 'iCal + .ics')),
      h('div.ira-status', null, 'Every Ira task also has a 1-click .ics export. Paste your Google Calendar private iCal link so Ira reads your schedule.'),
      h('div.ira-chan-row', null,
        h('label', null, 'Your Name'), oName,
        h('label', null, 'Your Email'), oEmail,
        h('label', null, 'Timezone'), oTz,
        h('label', null, 'Paste Google Calendar Secret iCal URL'), icsUrl),
      h('div.ira-task-actions', null,
        h('button.btn.sm.brand', {
          onclick: async () => {
            const payload = { owner: { name: oName.value.trim(), email: oEmail.value.trim(), tz: oTz.value.trim() || 'Asia/Kolkata' } };
            if (icsUrl.value.trim()) payload.calendar = { ics_url: icsUrl.value.trim() };
            await api('PUT', '/api/personal', payload);
            toast('Profile & calendar saved', { tone: 'mint' });
            refresh();
          },
        }, 'Save Profile'))));

    body.appendChild(grid);
  }

  return {
    el,
    setActive(on) {
      active = on;
      if (on) {
        refresh();
        if (!timer) timer = setInterval(() => { if (active) refresh(); }, 5000);
      } else {
        stage.stopAudio();
        speakingNow = false;
        if (timer) { clearInterval(timer); timer = null; }
      }
    },
    toTop() { el.scrollTo({ top: 0, behavior: 'smooth' }); },
  };
}
