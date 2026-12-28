"""sabha/skydive/protocol.py: handshake, frame authentication, rendezvous, approvals (docs/SKYDIVE.md 3, 5.3)."""

import json
import time

import pytest

from sabha.skydive import protocol as p

KEY = p.parse_key("11" * 32)
OTHER = p.parse_key("22" * 32)


def handshake(hands_key=KEY, hub_key=KEY):
    hello, nh = p.hands_hello("laptop", {"desktop": False})
    chal, nh2, nb = p.hub_challenge(hub_key, hello)
    assert nh2 == nh
    auth, hands_ch = p.hands_answer(hands_key, nh, chal)
    hub_ch = p.hub_verify(hub_key, nh, nb, auth)
    return hands_ch, hub_ch


def test_key_parse_and_new():
    k = p.new_key()
    assert len(k) == 64 and p.parse_key(k) == bytes.fromhex(k)
    assert p.parse_key("  " + k.upper() + "\n") == bytes.fromhex(k)
    for bad in ("", "abc", "zz" * 32, "11" * 31, "11" * 33):
        with pytest.raises(ValueError):
            p.parse_key(bad)


def test_derived_values_are_distinct_and_stable():
    assert p.topic(KEY) == p.topic(KEY) and p.topic(KEY) != p.topic(OTHER)
    assert p.topic(KEY).startswith("skd-") and len(p.topic(KEY)) == 28
    assert len({p.enc_key(KEY), KEY}) == 2


def test_handshake_and_frames_both_ways():
    hands_ch, hub_ch = handshake()
    t = hub_ch.seal({"t": "ready", "session": "s1"})
    assert hands_ch.open(t) == {"t": "ready", "session": "s1"}
    for i in range(3):
        msg = {"t": "obs", "re": str(i), "title": "Ünïcödé ✓ 日本"}
        assert hub_ch.open(hands_ch.seal(msg)) == msg


def test_wrong_key_fails_on_either_side():
    hello, nh = p.hands_hello("laptop")
    chal, _, nb = p.hub_challenge(OTHER, hello)  # a hub with another key (or an impostor)
    with pytest.raises(p.AuthError):
        p.hands_answer(KEY, nh, chal)
    chal, _, nb = p.hub_challenge(KEY, hello)
    auth, _ = p.hands_answer(KEY, nh, chal)
    with pytest.raises(p.AuthError):
        p.hub_verify(OTHER, nh, nb, auth)
    # hands with another key: the hub's proof already fails on the hands side
    with pytest.raises(p.AuthError):
        p.hands_answer(OTHER, nh, chal)


def test_handshake_rejects_garbage():
    with pytest.raises(p.ProtocolError):
        p.hub_challenge(KEY, {"t": "hello", "v": 99, "nonce": "00" * 16})
    with pytest.raises(p.ProtocolError):
        p.hub_challenge(KEY, {"t": "hello", "v": 1, "nonce": "xyz"})
    hello, nh = p.hands_hello("x")
    with pytest.raises(p.AuthError):
        p.hands_answer(KEY, nh, {"t": "challenge", "nonce": nh, "proof": "00" * 32})  # echoed nonce
    with pytest.raises(p.ProtocolError):
        p.hands_answer(KEY, nh, {"t": "ready"})


def test_tampered_frame_closes():
    hands_ch, hub_ch = handshake()
    text = hands_ch.seal({"t": "result", "status": "done"})
    obj = json.loads(text)
    obj["status"] = "blocked"
    with pytest.raises(p.ProtocolError):
        hub_ch.open(json.dumps(obj))


def test_replay_and_reorder_close():
    hands_ch, hub_ch = handshake()
    a = hands_ch.seal({"t": "ping"})
    b = hands_ch.seal({"t": "ping"})
    hub_ch.open(a)
    with pytest.raises(p.ProtocolError):
        hub_ch.open(a)  # replay
    hands_ch2, hub_ch2 = handshake()
    a2 = hands_ch2.seal({"t": "ping"})
    b2 = hands_ch2.seal({"t": "ping"})
    with pytest.raises(p.ProtocolError):
        hub_ch2.open(b2)  # skipped one
    assert b and a2


def test_reflection_is_rejected():
    hands_ch, hub_ch = handshake()
    from_hub = hub_ch.seal({"t": "act", "id": "1", "action": {"kind": "click"}})
    with pytest.raises(p.ProtocolError):
        hub_ch.open(from_hub)  # a frame the hub sent, bounced back at the hub


def test_frames_from_another_session_are_rejected():
    hands_a, hub_a = handshake()
    hands_b, hub_b = handshake()
    with pytest.raises(p.ProtocolError):
        hub_b.open(hands_a.seal({"t": "ping"}))


def test_bad_frames():
    _, hub_ch = handshake()
    for bad in ("not json", "[1,2]", json.dumps({"t": "x", "seq": 1}), json.dumps({"t": "x", "seq": 1, "mac": "zz"})):
        with pytest.raises(p.ProtocolError):
            hub_ch.open(bad)
    with pytest.raises(ValueError):
        hub_ch.seal({"no": "type"})


def test_frame_size_limit():
    hands_ch, _ = handshake()
    with pytest.raises(ValueError):
        hands_ch.seal({"t": "obs", "b64": "A" * (p.MAX_FRAME + 1)})
    assert hands_ch.send_seq == 0  # a refused frame does not burn a sequence number


def test_rendezvous_round_trip_and_rejections():
    now = time.time()
    body = p.seal_rendezvous(KEY, "https://abc.trycloudflare.com/", box="kaggle-2xT4", ts=now)
    doc = p.open_rendezvous(KEY, body, now=now)
    assert doc == {"url": "https://abc.trycloudflare.com", "box": "kaggle-2xT4", "ts": pytest.approx(now, abs=0.01)}
    assert p.open_rendezvous(OTHER, body, now=now) is None  # someone else's key
    assert p.open_rendezvous(KEY, body, now=now + p.RENDEZVOUS_MAX_AGE_S + 5) is None  # too old
    assert p.open_rendezvous(KEY, body, now=now + 3600, max_age_s=7200) is not None  # caller may allow older
    assert p.open_rendezvous(KEY, body, now=now - p.CLOCK_SKEW_S - 5) is None  # from the future
    raw = bytearray(p._unb64u(body))
    raw[-1] ^= 1
    assert p.open_rendezvous(KEY, p._b64u(bytes(raw)), now=now) is None  # tampered
    for junk in ("", "!!!", "hello world", "AAAA"):
        assert p.open_rendezvous(KEY, junk, now=now) is None
    with pytest.raises(ValueError):
        p.seal_rendezvous(KEY, "file:///etc/passwd")


def test_action_hash_is_order_independent():
    action = {"kind": "click", "id": 4, "x": 10, "y": 20}
    assert p.action_hash(action) == p.action_hash(dict(reversed(list(action.items()))))
    assert p.action_hash(action) != p.action_hash({**action, "id": 5})
