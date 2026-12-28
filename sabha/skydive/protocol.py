"""Shared by the hub and the hands: pairing key, handshake, frame authentication, rendezvous sealing,
approval signatures. docs/SKYDIVE.md section 3 and 5.3 describe what this implements.

Standard library only, except AES-GCM for the rendezvous (the `cryptography` package, imported lazily).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

VERSION = 1
MAX_FRAME = 8 * 1024 * 1024  # bytes of one JSON text frame on the link socket
PING_S = 15.0  # each side pings this often
DEAD_S = 45.0  # no frame for this long: the peer is gone
RENDEZVOUS_AAD = b"skydive/v1"
RENDEZVOUS_MAX_AGE_S = 1500.0  # the hub republishes every 10 min; an older announcement is from a dead tunnel
CLOCK_SKEW_S = 120  # a message dated this far in the future is still accepted


class ProtocolError(Exception):
    """A frame or handshake step that must close the link."""


class AuthError(ProtocolError):
    """The peer does not hold the pairing key (or tampered with the handshake)."""


# ------------------------------------------------------------------ key and derivations


def new_key() -> str:
    """A fresh pairing key: 32 random bytes as 64 lowercase hex characters."""
    return os.urandom(32).hex()


def parse_key(text: str | bytes) -> bytes:
    """The pairing key as bytes. Accepts the 64-hex form (whitespace around it is ignored)."""
    if isinstance(text, bytes):
        if len(text) == 32:
            return text
        text = text.decode("ascii", "replace")
    s = (text or "").strip().lower()
    if len(s) != 64 or any(c not in "0123456789abcdef" for c in s):
        raise ValueError("SKYDIVE_KEY must be 64 hex characters (run: python -m sabha.skydive.hands pair)")
    return bytes.fromhex(s)


def _mac(key: bytes, msg: str | bytes) -> bytes:
    return hmac.new(key, msg.encode("utf-8") if isinstance(msg, str) else msg, hashlib.sha256).digest()


def derive(key: bytes, label: str) -> bytes:
    return _mac(key, label)


def topic(key: bytes) -> str:
    """The ntfy topic both sides use. Knowing it lets someone read ciphertext only."""
    return "skd-" + derive(key, "skydive/topic").hex()[:24]


def enc_key(key: bytes) -> bytes:
    return derive(key, "skydive/enc")


def nonce() -> str:
    return os.urandom(16).hex()


def _hex_ok(s: object, n: int) -> bool:
    return isinstance(s, str) and len(s) == n and all(c in "0123456789abcdef" for c in s)


# ------------------------------------------------------------------ canonical JSON


def canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# ------------------------------------------------------------------ handshake


def hub_proof(key: bytes, nh: str, nb: str) -> str:
    return _mac(key, f"hub|{nh}|{nb}").hex()


def hands_proof(key: bytes, nb: str, nh: str) -> str:
    return _mac(key, f"hands|{nb}|{nh}").hex()


def session_key(key: bytes, nh: str, nb: str) -> bytes:
    return _mac(key, f"session|{nh}|{nb}")


def hands_hello(device: str, caps: dict | None = None) -> tuple[dict, str]:
    """Step 1 (hands). Returns the hello frame and the hands nonce to keep for step 3."""
    nh = nonce()
    return {"t": "hello", "v": VERSION, "device": str(device)[:80], "nonce": nh, "caps": dict(caps or {})}, nh


def hub_challenge(key: bytes, hello: dict) -> tuple[dict, str, str]:
    """Step 2 (hub). Validates the hello and returns (challenge frame, nh, nb)."""
    if not isinstance(hello, dict) or hello.get("t") != "hello":
        raise ProtocolError("expected hello")
    if hello.get("v") != VERSION:
        raise ProtocolError(f"protocol version {hello.get('v')!r} not supported (hub speaks {VERSION})")
    nh = hello.get("nonce")
    if not _hex_ok(nh, 32):
        raise ProtocolError("bad hello nonce")
    nb = nonce()
    return {"t": "challenge", "nonce": nb, "proof": hub_proof(key, nh, nb)}, nh, nb


def hands_answer(key: bytes, nh: str, challenge: dict) -> tuple[dict, "Channel"]:
    """Step 3 (hands). Checks the hub's proof; returns the auth frame and the hands' channel."""
    if not isinstance(challenge, dict) or challenge.get("t") != "challenge":
        raise ProtocolError("expected challenge")
    nb = challenge.get("nonce")
    proof = challenge.get("proof")
    if not _hex_ok(nb, 32) or not _hex_ok(proof, 64):
        raise AuthError("malformed challenge")
    if nb == nh:
        raise AuthError("hub echoed our nonce")
    if not hmac.compare_digest(proof, hub_proof(key, nh, nb)):
        raise AuthError("the hub does not hold this pairing key")
    return {"t": "auth", "proof": hands_proof(key, nb, nh)}, Channel(session_key(key, nh, nb), side="hands")


def hub_verify(key: bytes, nh: str, nb: str, auth: dict) -> "Channel":
    """Step 4 (hub). Checks the hands' proof; returns the hub's channel (then send {"t":"ready"} through it)."""
    if not isinstance(auth, dict) or auth.get("t") != "auth":
        raise ProtocolError("expected auth")
    proof = auth.get("proof")
    if not _hex_ok(proof, 64) or not hmac.compare_digest(proof, hands_proof(key, nb, nh)):
        raise AuthError("the hands do not hold this pairing key")
    return Channel(session_key(key, nh, nb), side="hub")


# ------------------------------------------------------------------ authenticated frames


class Channel:
    """Seals outgoing frames and opens incoming ones for one side of one session.

    Each direction has its own key, so a frame cannot be reflected back to its sender, and its own strictly
    increasing sequence number, so a frame cannot be replayed or dropped silently. Any failure raises
    ProtocolError and the caller must close the socket.
    """

    def __init__(self, skey: bytes, side: str):
        if side not in ("hub", "hands"):
            raise ValueError("side is hub or hands")
        h2b = _mac(skey, "dir|hands->hub")
        b2h = _mac(skey, "dir|hub->hands")
        self.side = side
        self._send_key, self._recv_key = (h2b, b2h) if side == "hands" else (b2h, h2b)
        self.send_seq = 0
        self.recv_seq = 0

    def seal(self, frame: dict) -> str:
        if not isinstance(frame, dict) or "t" not in frame:
            raise ValueError("a frame is a dict with a 't' field")
        body = {k: v for k, v in frame.items() if k not in ("seq", "mac")}
        self.send_seq += 1
        body["seq"] = self.send_seq
        body["mac"] = _mac(self._send_key, canonical(body)).hex()
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode("utf-8")) > MAX_FRAME:
            self.send_seq -= 1
            raise ValueError(f"frame too large ({len(text)} chars)")
        return text

    def open(self, text: str | bytes) -> dict:
        if isinstance(text, bytes):
            text = text.decode("utf-8", "strict")
        if len(text) > MAX_FRAME:
            raise ProtocolError("frame too large")
        try:
            obj = json.loads(text)
        except ValueError as e:
            raise ProtocolError(f"frame is not JSON: {e}") from None
        if not isinstance(obj, dict):
            raise ProtocolError("frame is not an object")
        mac = obj.pop("mac", None)
        seq = obj.get("seq")
        if not _hex_ok(mac, 64):
            raise ProtocolError("frame without a valid mac")
        if not hmac.compare_digest(mac, _mac(self._recv_key, canonical(obj)).hex()):
            raise ProtocolError("frame mac does not match")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq != self.recv_seq + 1:
            raise ProtocolError(f"frame out of order (got {seq!r}, expected {self.recv_seq + 1})")
        self.recv_seq = seq
        obj.pop("seq", None)
        if not isinstance(obj.get("t"), str):
            raise ProtocolError("frame without a type")
        return obj


# ------------------------------------------------------------------ rendezvous (ntfy)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64u(text: str) -> bytes:
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def seal_rendezvous(key: bytes, url: str, box: str = "", ts: float | None = None) -> str:
    """The ntfy message body announcing where the hub is. Only holders of the pairing key can read or forge it."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not (url.startswith("https://") or url.startswith("http://")):
        raise ValueError("rendezvous url must be http(s)")
    payload = canonical({"v": VERSION, "url": url, "box": box, "ts": round(ts if ts is not None else time.time(), 3)})
    n = os.urandom(12)
    return _b64u(n + AESGCM(enc_key(key)).encrypt(n, payload, RENDEZVOUS_AAD))


def open_rendezvous(key: bytes, body: str, now: float | None = None,
                    max_age_s: float = RENDEZVOUS_MAX_AGE_S) -> dict | None:
    """The announcement in an ntfy message body, or None if it is not ours, tampered with, or too old."""
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:  # pragma: no cover - cryptography is a dependency
        raise
    try:
        raw = _unb64u(body)
    except (ValueError, TypeError):
        return None
    if len(raw) < 12 + 16:
        return None
    try:
        payload = AESGCM(enc_key(key)).decrypt(raw[:12], raw[12:], RENDEZVOUS_AAD)
        doc = json.loads(payload)
    except (InvalidTag, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("v") != VERSION:
        return None
    url, ts = doc.get("url"), doc.get("ts")
    if not isinstance(url, str) or not (url.startswith("https://") or url.startswith("http://")):
        return None
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    t = time.time() if now is None else now
    if ts < t - max_age_s or ts > t + CLOCK_SKEW_S:
        return None
    return {"url": url.rstrip("/"), "box": str(doc.get("box") or ""), "ts": float(ts)}


# ------------------------------------------------------------------ approvals
#
# Approvals are given on the laptop only (docs/SKYDIVE.md 5.3). The box holds SKYDIVE_KEY and serves the Sabha UI,
# so nothing it relays or any secret its pages hold can stand as a person's consent. An approval is bound to the
# exact action by this hash, so a changed action needs a new approval.


def action_hash(action: dict) -> str:
    return hashlib.sha256(canonical(action)).hexdigest()[:32]
