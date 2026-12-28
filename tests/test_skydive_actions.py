"""sabha/skydive/actions.py and prompt.py: tool calls -> actions, coordinate scaling, observation rendering."""

import json

from sabha.skydive import actions as A
from sabha.skydive import prompt as P

SHOT = A.Shot(w=1280, h=800, element_ids=frozenset({3, 12}), tab_ids=frozenset({"T1", "T2"}))


def call(name, **args):
    return A.parse_call(name, json.dumps(args), SHOT)


def test_tool_schemas_are_well_formed():
    names = [t["function"]["name"] for t in A.TOOLS]
    assert len(names) == len(set(names)) == len(A.TOOL_NAMES)
    for t in A.TOOLS:
        params = t["function"]["parameters"]
        assert params["type"] == "object" and set(params["required"]) <= set(params["properties"])


def test_click_scales_0_1000_to_css_pixels():
    p = call("click", element="Run all", x=500, y=500)
    assert p.kind == "act" and p.action == {"kind": "click", "x": 640, "y": 400, "element": "Run all", "button": "left", "clicks": 1}
    edge = call("click", element="corner", x=1000, y=1000).action
    assert (edge["x"], edge["y"]) == (1279, 799)  # clamped inside the image
    assert call("click", element="b", x=0, y=0).action["x"] == 0


def test_click_by_id_and_bad_ids():
    p = call("click", element="Run all", x=10, y=10, id=12)
    assert p.action["id"] == 12
    assert call("click", element="only id", id=3).action == {"kind": "click", "id": 3, "element": "only id", "button": "left", "clicks": 1}
    bad = call("click", element="x", x=1, y=1, id=99)
    assert bad.kind == "error" and "not in the latest element list" in bad.text


def test_invalid_calls_become_errors_for_the_model():
    cases = [
        ("click", {"element": "x", "x": 1200, "y": 3}),
        ("click", {"element": "x", "x": "abc", "y": 3}),
        ("click", {"element": "x", "x": True, "y": 3}),
        ("click", {"element": "x"}),
        ("click", {"element": "x", "x": 1, "y": 1, "button": "side"}),
        ("type", {"text": ""}),
        ("type", {"text": "a" * (A.MAX_TEXT + 1)}),
        ("press", {"keys": "Control++"}),
        ("press", {"keys": ""}),
        ("scroll", {"direction": "sideways"}),
        ("scroll", {"direction": "down", "amount": 99}),
        ("navigate", {"url": "javascript:alert(1)"}),
        ("navigate", {"url": "file:///C:/Windows"}),
        ("navigate", {"url": "chrome://settings"}),
        ("navigate", {"url": "not a url"}),
        ("switch_tab", {"tab": "T9"}),
        ("wait", {"seconds": 60}),
        ("answer", {}),
        ("teleport", {}),
    ]
    for name, args in cases:
        p = A.parse_call(name, json.dumps(args), SHOT)
        assert p.kind == "error", (name, args, p)
    assert A.parse_call("click", "{not json", SHOT).kind == "error"
    assert A.parse_call("click", "[1,2]", SHOT).kind == "error"


def test_lenient_number_forms_from_models():
    p = A.parse_call("click", {"element": "x", "x": "250", "y": 500.0}, SHOT)
    assert p.kind == "act" and (p.action["x"], p.action["y"]) == (320, 400)


def test_type_scroll_keys_urls():
    t = call("type", text="नमस्ते ✓", x=500, y=100, clear=True, submit=True).action
    assert t == {"kind": "type", "text": "नमस्ते ✓", "x": 640, "y": 80, "clear": True, "submit": True}
    assert call("type", text="hi").action == {"kind": "type", "text": "hi", "clear": False, "submit": False}
    s = call("scroll", direction="down").action
    assert s == {"kind": "scroll", "dx": 0, "dy": 640, "x": 640, "y": 400}
    assert call("scroll", direction="left", amount=0.5).action["dx"] == -640
    assert call("press", keys="Control+Shift+Enter").action == {"kind": "press", "keys": "Control+Shift+Enter"}
    assert call("navigate", url="kaggle.com/code").action["url"] == "https://kaggle.com/code"
    assert call("new_tab", url="http://localhost:8080/x").action["url"] == "http://localhost:8080/x"
    assert call("navigate", url="about:blank").action["url"] == "about:blank"


def test_answer_and_ask():
    assert call("answer", content="Done: 441").kind == "answer"
    a = call("ask_user", question="Which account?")
    assert a.kind == "ask" and a.text == "Which account?"


def test_pointing_without_a_screenshot_is_refused():
    assert A.parse_call("click", json.dumps({"element": "x", "x": 5, "y": 5}), None).kind == "error"
    assert A.parse_call("type", json.dumps({"text": "hello"}), None).kind == "act"
    assert A.parse_call("navigate", json.dumps({"url": "https://example.com"}), None).kind == "act"


OBS = {
    "tab": "T1", "url": "https://www.kaggle.com/code/me/nb/edit", "title": "nb | Kaggle",
    "viewport": {"w": 1280, "h": 800, "dpr": 1, "scroll_x": 0, "scroll_y": 100, "doc_h": 2000},
    "shot": {"mime": "image/jpeg", "b64": "AAAA", "w": 1280, "h": 800},
    "elements": [
        {"id": 12, "role": "button", "name": "Run all", "tag": "button", "box": [600, 40, 80, 20], "state": ["disabled"]},
        {"id": 3, "role": "textbox", "name": "Password", "tag": "input", "type": "password", "value": "•••", "box": [0, 0, 128, 80]},
    ],
    "tabs": [{"id": "T1", "url": "u", "title": "nb | Kaggle", "active": True}, {"id": "T2", "url": "u2", "title": "Colab", "active": False}],
    "dialog": None, "frames": {"cross_origin": 2},
}


def test_observation_rendering():
    text = P.observation_text(OBS)
    assert '[12] button "Run all" @(500,62) disabled' in text
    assert "[3] password field" in text and "•••" in text
    assert "T2: Colab" in text and "Scroll: 100 px above the screen, 1100 px below." in text
    assert "2 embedded frame(s)" in text
    msg = P.observation_message(OBS)
    assert msg["content"][0]["text"] == "<observation>\n"
    assert msg["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"
    assert msg["content"][-1]["text"].endswith("</observation>")


def test_trim_keeps_last_three_images_and_one_list():
    history = [{"role": "system", "content": P.SYSTEM_PROMPT}, P.task_message("do it")]
    for _ in range(5):
        history.append(P.observation_message(OBS))
        history.append({"role": "assistant", "content": "", "tool_calls": []})
    out = P.trim(history, hysteresis=False)
    images = [part for m in out if isinstance(m.get("content"), list) for part in m["content"] if part.get("type") == "image_url"]
    evicted = [part for m in out if isinstance(m.get("content"), list) for part in m["content"] if part.get("text") == P.EVICTED_SHOT]
    lists = [part for m in out if isinstance(m.get("content"), list) for part in m["content"]
             if "Elements on screen" in part.get("text", "")]
    assert len(images) == 3 and len(evicted) == 2 and len(lists) == 1
    assert all("_obs" not in m for m in out)
    assert history[2]["content"][1]["type"] == "image_url"  # the stored history is not modified
    older = [part["text"] for part in out[2]["content"] if part.get("type") == "text"]
    assert any(P.EVICTED_LIST in t and "Address: https://www.kaggle.com" in t and t.endswith("</observation>") for t in older)


def test_shotless_observation_says_so():
    obs = dict(OBS, shot=None, shot_error="window minimised")
    assert "No screenshot this time (window minimised)" in P.observation_text(obs)
    assert all(p.get("type") != "image_url" for p in P.observation_message(obs)["content"])


def test_trim_hysteresis_moves_the_cut_in_jumps():
    def kept(n):
        history = [P.task_message("t")] + [P.observation_message(OBS) for _ in range(n)]
        out = P.trim(history, keep_turns=0)  # screenshots only; folding of old steps is tested in test_skydive_long_tasks
        return [i for i, m in enumerate(out[1:]) if m["content"][1].get("type") == "image_url"]
    assert kept(3) == [0, 1, 2] and kept(5) == [0, 1, 2, 3, 4]
    assert kept(6) == [3, 4, 5] and kept(8) == [3, 4, 5, 6, 7] and kept(9) == [6, 7, 8]
    for n in range(1, 30):  # never fewer than 3, never more than 5, and only the newest
        k = kept(n)
        assert min(n, 3) <= len(k) <= 5 and k == list(range(n - len(k), n))


def test_observation_renders_downloads_and_stays_compatible_without_them():
    # Old hands without a downloads key work without adding a Downloads line.
    assert "Downloads (" not in P.observation_text(OBS)
    assert "Downloads (" not in P.observation_text(dict(OBS, downloads=[]))

    obs_dl = dict(
        OBS,
        downloads=[
            {"name": "report.pdf", "bytes": 1258291, "total": 1258291, "state": "done", "reason": ""},
            {
                "name": "setup.exe",
                "bytes": 0,
                "total": 0,
                "state": "blocked",
                "reason": "executable download needs the user's approval",
            },
        ],
    )
    rendered = P.observation_text(obs_dl)
    assert (
        "Downloads (saved on the laptop in the agent's downloads folder; you cannot open them): "
        "report.pdf 1.2 MB done; setup.exe blocked (executable download needs the user's approval)"
    ) in rendered
    assert "downloads" in P.SYSTEM_PROMPT.lower()
    assert "cannot open" in P.SYSTEM_PROMPT.lower()
