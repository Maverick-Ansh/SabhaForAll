// Live Ira turn client: POST /api/ira/turns and read its Server-Sent Events as they arrive.
// If the connection drops mid-turn it reattaches with GET /api/ira/turns/{id}?after=<last n>, so nothing
// is lost or repeated (the server keeps the turn running and replays from its ring).
//
// const turn = startTurn({ text, source, request_id }, { headers, onEvent });
// await turn.done  -> the ira.end payload      turn.cancel(reason)      turn.id (once known)

const BASE = '/api/ira/turns';

export function newRequestId() {
  return 'rq_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
}

async function* sse(response, signal) {
  const reader = response.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return;
      buf += dec.decode(value, { stream: true });
      let cut;
      while ((cut = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, cut);
        buf = buf.slice(cut + 2);
        for (const line of frame.split('\n')) if (line.startsWith('data: ')) yield JSON.parse(line.slice(6));
      }
      if (signal?.aborted) return;
    }
  } finally {
    reader.releaseLock?.();
  }
}

export function startTurn(body, { headers = {}, onEvent, retries = 6 } = {}) {
  const ctl = new AbortController();
  const handle = { id: null, last: 0, ended: false, cancel: null, done: null };
  const h = { ...headers, 'Content-Type': 'application/json' };

  async function consume(res) {
    if (!res.ok) {
      let msg = 'HTTP ' + res.status;
      try {
        msg = (await res.json()).error || msg;
      } catch {}
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    handle.id ||= res.headers.get('X-Ira-Turn');
    for await (const ev of sse(res, ctl.signal)) {
      handle.id ||= ev.turn_id;
      if (ev.n <= handle.last) continue; // a replay overlap after reattaching
      handle.last = ev.n;
      try {
        onEvent?.(ev);
      } catch (e) {
        console.error('ira turn event handler', e);
      }
      if (ev.type === 'ira.end') {
        handle.ended = true;
        return ev.payload;
      }
    }
    return null; // stream closed without an end: reattach
  }

  handle.done = (async () => {
    let res = await fetch(BASE, {
      method: 'POST',
      headers: h,
      body: JSON.stringify({ ...body, request_id: body.request_id || newRequestId() }),
      signal: ctl.signal,
    });
    let end = await consume(res).catch((e) => {
      if (e.status) throw e; // an HTTP error is an answer, not a dropped line
      return null;
    });
    for (let attempt = 0; !end && attempt < retries && !ctl.signal.aborted; attempt++) {
      if (!handle.id) throw new Error('Lost the connection before Ira accepted the message');
      await new Promise((r) => setTimeout(r, Math.min(4000, 250 * 2 ** attempt)));
      try {
        res = await fetch(`${BASE}/${encodeURIComponent(handle.id)}?after=${handle.last}`, { headers: h, signal: ctl.signal });
        end = await consume(res);
      } catch (e) {
        if (e.status === 404) throw new Error('This reply is no longer available');
      }
    }
    if (!end) throw new Error(ctl.signal.aborted ? 'stopped' : 'Lost the connection to Ira');
    return end;
  })();

  handle.cancel = async (reason = 'stop') => {
    if (!handle.id || handle.ended) return;
    try {
      await fetch(`${BASE}/${encodeURIComponent(handle.id)}/cancel`, {
        method: 'POST',
        headers: h,
        body: JSON.stringify({ reason }),
      });
    } catch {}
  };
  handle.detach = () => ctl.abort();
  return handle;
}
