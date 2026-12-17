// Emotion director: decides which mood the face actually shows, so a companion stays in character
// while she talks instead of flipping expression on every sentence.
//
// Inputs arrive every animation frame (the acting cue under the voice right now, app state, a caption
// mood); the director applies four rules before anything reaches the rig:
//   1. Persona: each companion has a temperament. Chloe never giggles, Sora may. Moods outside a
//      persona's range are remapped to her nearest in-character mood, and her expressiveness scales
//      how far any mood is played.
//   2. Dwell: a shown mood is held for a minimum time. Auto-detected moods (keyword guesses from the
//      text) must also persist before they take over; explicit acting tags from the model win sooner.
//   3. Hold through gaps: the pauses between sentences and clips keep the current mood. Only after
//      speech has really ended does the face ease back to calm.
//   4. Gestures: one-shot moves (wink, laugh, jolt, pop, nod) play only for explicit cues, and at most
//      one per few seconds, so a stray "!" never makes her wink mid-sentence.
//
// Pure logic, no DOM: tests/ira_director.test.mjs drives it with a fake clock.

export const PERSONAS = {
  ira: { range: 0.85, remap: { shy: 'warm' } },
  aria: { range: 0.9, remap: {} },
  diya: { range: 0.9, remap: { shy: 'warm' } },
  chloe: { range: 0.7, remap: { laugh: 'happy', shy: 'warm', playful: 'proud', excited: 'proud', surprised: 'curious', sad: 'concerned' } },
  sora: { range: 1, remap: { sad: 'concerned' } },
  maya: { range: 0.9, remap: {} },
  zara: { range: 0.8, remap: { shy: 'curious' } },
  meera: { range: 0.7, remap: { laugh: 'happy', shy: 'warm', playful: 'warm', excited: 'proud', sad: 'concerned' } },
  elena: { range: 0.75, remap: { laugh: 'happy', shy: 'warm', excited: 'happy' } },
  tara: { range: 0.95, remap: { shy: 'playful' } },
};

// How long a shown mood is held before another may replace it (ms).
export const DWELL = { tagged: 900, auto: 3000, slow: 3200 };
// How long an auto-detected mood must persist before it is believed (ms).
export const SETTLE_AUTO = 420;
// Quiet after speech before the face returns to calm (ms).
export const RELEASE_MS = 1100;
// Minimum gap between one-shot gestures (ms).
export const GESTURE_GAP_MS = 5200;
// Moods that may interrupt a held mood quickly when explicitly tagged (they react to news).
const URGENT = new Set(['surprised', 'concerned', 'sad']);
const SLOW = new Set(['concerned', 'sad']);

/**
 * @param {string} personaId  companion id (keys of PERSONAS)
 * @param {object} [opts]
 * @param {(mood: string) => boolean} [opts.hasGesture]  whether a mood has a one-shot move
 */
export function createDirector(personaId = 'ira', { hasGesture = () => true } = {}) {
  let persona = PERSONAS[personaId] || PERSONAS.ira;
  let shown = 'idle',
    shownAt = -1e9,
    shownTagged = false,
    candidate = null,
    candidateAt = 0,
    lastVoiceAt = -1e9,
    lastGestureAt = -1e9,
    gesture = null;

  const inCharacter = (mood) => persona.remap[mood] || mood;

  function show(mood, now, tagged) {
    if (mood === shown) return;
    shown = mood;
    shownAt = now;
    shownTagged = tagged;
    candidate = null;
    // Only explicit cues earn the mood's one-shot gesture, and never too often.
    if (tagged && hasGesture(mood) && now - lastGestureAt >= GESTURE_GAP_MS) {
      lastGestureAt = now;
      gesture = mood;
    }
  }

  function dwellFor(mood, tagged) {
    if (SLOW.has(mood)) return DWELL.slow;
    return tagged ? DWELL.tagged : DWELL.auto;
  }

  /**
   * One frame of direction.
   * @param {object} f
   * @param {number} f.now        performance.now()
   * @param {string|null} f.preview  forced mood (expression preview): shown at once, no rules
   * @param {string|null} f.voice    mood under the audio right now (null in gaps)
   * @param {boolean} f.tagged       voice mood came from an explicit acting tag
   * @param {boolean} f.speaking     a speech session is active (audio playing or queued)
   * @param {string|null} f.ambient  mood from app state when not speaking (think, warm, caption mood)
   * @returns {{mood: string, intensity: number, gesture: string|null}}
   *   gesture: the mood whose one-shot move should play this frame (set once per allowed switch)
   */
  function update({ now, preview = null, voice = null, tagged = false, speaking = false, ambient = null }) {
    gesture = null;
    if (preview) {
      if (preview !== shown) {
        show(preview, now, false);
        gesture = hasGesture(preview) ? preview : null; // previews always demo their move
      }
      return { mood: preview, intensity: 1, gesture };
    }
    if (speaking || voice) lastVoiceAt = now;
    const inSpeech = now - lastVoiceAt < RELEASE_MS;

    let want;
    if (voice) want = inCharacter(voice);
    else if (inSpeech) want = shown; // a pause between sentences or clips: hold the face
    else want = inCharacter(ambient || 'idle');

    if (want === shown) {
      candidate = null;
    } else {
      const held = now - shownAt;
      const fromVoice = Boolean(voice);
      const explicit = fromVoice && tagged;
      if (!fromVoice) {
        // Leaving speech (or a state change while quiet): wait out the dwell, then go.
        if (held >= dwellFor(shown, shownTagged)) show(want, now, false);
      } else if (explicit) {
        const minHold = URGENT.has(want) ? 0 : dwellFor(shown, shownTagged) * (shownTagged ? 1 : 0.45);
        if (held >= minHold) show(want, now, true);
      } else {
        // Auto-detected: must persist, and must outlast the current mood's dwell.
        if (candidate !== want) {
          candidate = want;
          candidateAt = now;
        }
        if (now - candidateAt >= SETTLE_AUTO && held >= dwellFor(shown, shownTagged)) show(want, now, false);
      }
    }
    return { mood: shown, intensity: shown === 'idle' ? 1 : persona.range, gesture };
  }

  return {
    update,
    current: () => shown,
    setPersona(id) {
      persona = PERSONAS[id] || PERSONAS.ira;
      shown = inCharacter(shown);
    },
    reset(now = 0) {
      shown = 'idle';
      shownAt = now - 1e6;
      shownTagged = false;
      candidate = null;
    },
  };
}
