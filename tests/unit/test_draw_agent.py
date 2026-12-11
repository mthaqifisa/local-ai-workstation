"""The board AI: action checks, reply parsing, the turn loop and the provider adapters (no network)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, ClassVar

import httpx
import pytest

from law.draw import actions, agent, providers


def reply(say: str = "ok", acts: list[dict[str, Any]] | None = None) -> actions.Reply:
    return actions.Reply(say=say, actions=acts or [])


def test_well_formed_actions_on_known_shapes_pass_with_defaults_filled() -> None:
    checked = actions.check(reply("Added a login screen", [
        {"op": "create", "ref": "login", "kind": "box", "x": 10, "y": 20, "text": "Login"},
        {"op": "connect", "from": "shape:a", "to": "login", "text": "opens"},
        {"op": "move", "id": "shape:a", "x": 0, "y": 0},
    ]), {"shape:a"})
    assert checked.rejected == []
    assert checked.actions[0] == {"op": "create", "ref": "login", "kind": "box", "x": 10, "y": 20, "w": 200,
                                  "h": 100, "text": "Login", "color": "black"}
    assert checked.actions[1]["from"] == "shape:a" and checked.actions[1]["to"] == "login"


@pytest.mark.parametrize(("action", "reason"), [
    ({"op": "update", "id": "shape:ghost", "text": "x"}, "unknown shape id shape:ghost"),
    ({"op": "connect", "from": "shape:a", "to": "nowhere"}, "unknown shape id nowhere"),
    ({"op": "create", "ref": "shape:a", "kind": "box", "x": 0, "y": 0}, "already on the board"),
    ({"op": "create", "ref": "b", "kind": "spaceship", "x": 0, "y": 0}, "kind"),
    ({"op": "create", "ref": "b", "kind": "box", "x": 1e9, "y": 0}, "x"),
    ({"op": "paint", "id": "shape:a"}, "op"),
    ({"op": "move", "id": "shape:a", "x": 0, "y": 0, "z": 3}, "z"),
])
def test_bad_or_unknown_actions_are_dropped_with_a_reason(action: dict[str, Any], reason: str) -> None:
    checked = actions.check(reply(acts=[action]), {"shape:a"})
    assert checked.actions == []
    assert reason in checked.rejected[0]["reason"]


def test_a_deleted_shape_cannot_be_used_later_in_the_turn() -> None:
    checked = actions.check(reply(acts=[{"op": "delete", "id": "shape:a"},
                                        {"op": "label", "id": "shape:a", "text": "x"}]), {"shape:a"})
    assert [a["op"] for a in checked.actions] == ["delete"] and len(checked.rejected) == 1


def test_a_shape_can_go_inside_a_frame_on_the_board_or_made_this_turn() -> None:
    checked = actions.check(reply(acts=[
        {"op": "create", "ref": "f", "kind": "frame", "x": 0, "y": 0, "w": 360, "h": 740, "text": "Home"},
        {"op": "create", "ref": "a", "kind": "box", "x": 10, "y": 10, "in": "f"},
        {"op": "create", "ref": "b", "kind": "box", "x": 10, "y": 10, "in": "shape:frame"},
        {"op": "create", "ref": "c", "kind": "box", "x": 10, "y": 10, "in": "shape:gone"},
    ]), {"shape:frame"})
    assert [a["ref"] for a in checked.actions] == ["f", "a", "b"]
    assert checked.actions[1]["in"] == "f"
    assert checked.rejected[0]["reason"] == "unknown shape id shape:gone"


def test_one_turn_is_capped() -> None:
    many = [{"op": "create", "ref": f"n{i}", "kind": "note", "x": i, "y": 0} for i in range(actions.MAX_ACTIONS + 5)]
    checked = actions.check(reply(acts=many), set())
    assert len(checked.actions) == actions.MAX_ACTIONS and len(checked.rejected) == 5


@pytest.mark.parametrize("text", [
    '{"say": "hi", "actions": []}',
    '```json\n{"say": "hi", "actions": []}\n```',
    'Sure! {"say": "hi", "actions": []} Hope that helps.',
])
def test_replies_are_read_through_fences_and_chatter(text: str) -> None:
    assert actions.parse_reply(text).say == "hi"


@pytest.mark.parametrize("text", ["no json here", '{"say": 1, "actions": "x"}', '{"say": "a" '])
def test_unusable_replies_are_errors(text: str) -> None:
    with pytest.raises(ValueError, match="AI"):
        actions.parse_reply(text)


def test_the_board_text_lists_shapes_words_and_recent_talk() -> None:
    shapes = [agent.Shape.model_validate({"id": "shape:a", "kind": "box", "x": 1.4, "y": 2, "w": 10, "h": 5,
                                          "text": "Cart", "by": "ai"}),
              agent.Shape.model_validate({"id": "shape:b", "kind": "arrow", "from": "shape:a", "to": "shape:c"})]
    text = agent.board_text(shapes, [agent.Said(who="owner", text="start with the cart")], "add checkout")
    assert '"id": "shape:a"' in text and '"by": "ai"' in text and '"from": "shape:a"' in text
    assert "owner: start with the cart" in text and text.endswith("The owner says: add checkout")
    assert "(the board is empty)" in agent.board_text([], [], "")


def asker(answers: list[str]) -> tuple[agent.Ask, list[providers.Call]]:
    calls: list[providers.Call] = []

    async def ask(call: providers.Call) -> str:
        calls.append(call)
        return answers[len(calls) - 1]

    return ask, calls


async def test_a_turn_retries_once_with_the_error_when_the_json_is_unusable() -> None:
    ask, calls = asker(["I will draw a box", '{"say": "done", "actions": [{"op": "delete", "id": "shape:x"}]}'])
    checked = await agent.turn(ask, [agent.Shape(id="shape:x", kind="box")], [], "remove it", "aW1n")
    assert checked.say == "done" and checked.actions == [{"op": "delete", "id": "shape:x"}]
    assert len(calls) == 2 and "could not be used" in calls[1].text and calls[1].image_png_b64 == "aW1n"


async def test_a_turn_gives_up_after_the_second_unusable_answer() -> None:
    ask, _ = asker(["nope", "still nope"])
    with pytest.raises(ValueError):
        await agent.turn(ask, [], [], "hi", None)


def mock_http(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    real = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(providers.httpx, "AsyncClient", client)


async def test_openai_compatible_sends_the_screenshot_and_asks_for_json(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["auth"] = str(request.url), request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"say":"hi","actions":[]}'}}]})

    mock_http(monkeypatch, handler)
    out = await providers.openai_compatible("https://api.example.com/v1/", "sk-test", "m1",
                                            providers.Call("sys", "words", "UE5H"), "OpenAI")
    assert out == '{"say":"hi","actions":[]}'
    assert seen["url"] == "https://api.example.com/v1/chat/completions" and seen["auth"] == "Bearer sk-test"
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert seen["body"]["messages"][1]["content"][0]["image_url"]["url"] == "data:image/png;base64,UE5H"


@pytest.mark.parametrize(("status", "kind"), [(401, "auth"), (429, "rate_limit"), (404, "bad_model"),
                                              (500, "failed")])
async def test_provider_errors_get_a_kind(monkeypatch: pytest.MonkeyPatch, status: int, kind: str) -> None:
    mock_http(monkeypatch, lambda _r: httpx.Response(status, text="nope"))
    with pytest.raises(providers.ProviderError) as err:
        await providers.openai_compatible("https://x/v1", "k", "m", providers.Call("s", "t", None), "Gemini")
    assert err.value.kind == kind


async def test_an_unreachable_provider_is_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    mock_http(monkeypatch, handler)
    with pytest.raises(providers.ProviderError) as err:
        await providers.list_models("https://x/v1", "k", "OpenAI")
    assert err.value.kind == "offline"


async def test_model_lists_drop_geminis_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_http(monkeypatch, lambda _r: httpx.Response(200, json={"data": [{"id": "models/g-2"}, {"id": "g-1"}]}))
    assert await providers.list_models("https://x/v1", "k", "Gemini") == ["g-1", "g-2"]


def test_every_cloud_provider_explains_its_setup_and_local_needs_none() -> None:
    assert providers.setup_steps("local") == []
    for pid in ("claude", "openai", "gemini", "custom"):
        steps = " ".join(providers.setup_steps(pid))
        assert "~/LAW/state/.env" in steps and "never written to the repo" in steps and "paid" in steps
    assert "https://platform.claude.com/settings/keys" in " ".join(providers.setup_steps("claude"))


def test_keys_are_masked() -> None:
    assert providers.mask("sk-ant-1234567890abcd") == "…abcd"
    assert providers.mask("short") == "set"


class FakeClaude:
    """Stands in for anthropic.AsyncAnthropic; records the request and returns a canned message."""

    last: ClassVar[dict[str, Any]] = {}
    stop_reason = "end_turn"

    def __init__(self, **kwargs: Any) -> None:
        FakeClaude.last = {"client": kwargs}
        self.beta = self
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        FakeClaude.last["request"] = kwargs
        block = type("Block", (), {"type": "text", "text": '{"say":"hi","actions":[]}'})()
        return type("Msg", (), {"stop_reason": FakeClaude.stop_reason, "content": [block]})()

    async def close(self) -> None:
        return None


async def test_claude_gets_the_image_a_json_schema_low_effort_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClaude)
    FakeClaude.stop_reason = "end_turn"
    out = await providers.claude("sk-ant-test", "claude-opus-5-5", providers.Call("sys", "words", "UE5H"),
                                 actions.REPLY_SCHEMA)
    req = FakeClaude.last["request"]
    assert out == '{"say":"hi","actions":[]}' and FakeClaude.last["client"]["api_key"] == "sk-ant-test"
    assert req["messages"][0]["content"][0]["source"]["data"] == "UE5H" and req["system"] == "sys"
    assert req["output_config"]["effort"] == "low" and req["output_config"]["format"]["type"] == "json_schema"
    assert req["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in req["betas"]


async def test_a_claude_refusal_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClaude)
    FakeClaude.stop_reason = "refusal"
    with pytest.raises(providers.ProviderError) as err:
        await providers.claude("k", "m", providers.Call("s", "t", None), actions.REPLY_SCHEMA)
    assert err.value.kind == "refused"


BRIEF = "name: Pocket Wallet\nrepo: pocket-wallet\nstack:\nkind: software\nusers: adults paying at shops\n" \
        "summary: An e-wallet for paying by QR.\ndetails:\nScreens: Login, Home, Scan.\nFlows: Login -> Home."


async def test_a_brief_is_drafted_from_the_board_and_cleaned() -> None:
    calls: list[providers.Call] = []

    async def ask(call: providers.Call) -> str:
        calls.append(call)
        return f"Here is the brief:\n```\n{BRIEF}\n```"

    shapes = [agent.Shape(id="shape:a", kind="frame", text="Login")]
    text = await agent.brief(ask, shapes, [], "", "aW1n")
    assert text.startswith("name: Pocket Wallet") and "```" not in text and text.endswith("Login -> Home.")
    assert len(calls) == 1 and calls[0].system == agent.BRIEF_SYSTEM and calls[0].image_png_b64 == "aW1n"
    assert '"text": "Login"' in calls[0].text and "Draft the project brief" in calls[0].text


async def test_an_unusable_brief_is_asked_for_once_more_then_refused() -> None:
    answers = iter(["name: X\nsummary:\n", BRIEF])
    seen: list[str] = []

    async def ask(call: providers.Call) -> str:
        seen.append(call.text)
        return next(answers)

    assert (await agent.brief(ask, [], [], "an e-wallet", None)).startswith("name: Pocket Wallet")
    assert "please fill in: summary, details" in seen[1]

    async def never(call: providers.Call) -> str:
        return "I like the board."

    with pytest.raises(ValueError, match="please fill in"):
        await agent.brief(never, [], [], "", None)


def test_a_mockup_is_checked_like_a_shape_and_capped_per_turn() -> None:
    screen = {"op": "mockup", "ref": "login", "x": 0, "y": 0, "html": "<h1>Hi</h1>"}
    ok = actions.check(reply(acts=[screen, {"op": "connect", "from": "login", "to": "shape:a"}]), {"shape:a"})
    assert ok.rejected == [] and ok.actions[0] == {**screen, "w": 390, "h": 844, "name": "Mockup", "notes": []}
    too_many = actions.check(reply(acts=[{**screen, "ref": f"s{i}"} for i in range(actions.MAX_MOCKUPS + 1)]), set())
    assert len(too_many.actions) == actions.MAX_MOCKUPS and "mockups in one turn" in too_many.rejected[0]["reason"]
    assert too_many.rejected[0]["action"]["html"] == "…"  # the markup is not repeated back
    bad = actions.check(reply(acts=[{**screen, "html": ""}, {**screen, "w": 50}, {**screen, "src": "x"}]), set())
    assert bad.actions == [] and len(bad.rejected) == 3
    # the model may not hand the board a picture of its own: images come only from LAW's renderer
    image = actions.check(reply(acts=[{"op": "image", "ref": "x", "x": 0, "y": 0, "src": "https://e.com/a.png"}]), set())
    assert image.actions == [] and image.rejected


def test_mockup_pages_load_nothing_from_anywhere() -> None:
    from law.draw import render

    page = render.page_html("<h1>Login</h1>")
    assert "default-src 'none'" in page and "img-src data:" in page and "<h1>Login</h1>" in page
    assert ".btn.primary" in page and ".ic-qr" in page  # the wireframe kit and its icons are always there
    assert "device phone" in render.page_html("x") and "device desktop" in render.page_html("x", 1280, 800)
    noted = render.page_html("x", notes=["<b>pay</b>"])
    assert "&lt;b&gt;pay&lt;/b&gt;" in noted  # notes are text, never markup


async def test_turns_without_mockups_never_start_a_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    from law.draw import render

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/nonexistent")
    acts = [{"op": "create", "ref": "a", "kind": "box", "x": 0, "y": 0}]
    assert await render.render_mockups(acts) == (acts, [])


def test_screens_in_a_row_are_spread_so_arrows_fit_and_framed_ones_stay() -> None:
    from law.draw import render

    def pic(ref: str, x: float, y: float = 0, **kw: Any) -> dict[str, Any]:
        return {"op": "image", "ref": ref, "x": x, "y": y, "w": 790, "h": 916, "src": "data:", **kw}

    acts = [pic("a", 0), pic("b", 500), {"op": "connect", "from": "a", "to": "b"}, pic("c", 900),
            pic("d", 0, 2000), pic("e", 100, 0, **{"in": "f"})]
    out = render.space_out(acts)
    xs = {a["ref"]: a["x"] for a in out if a.get("ref")}
    gap = 790 + render.FLOW_GAP
    assert xs == {"a": 0, "b": gap, "c": 2 * gap, "d": 0, "e": 100}  # another row and a framed one keep their place
    assert out[2] == acts[2]


def test_notes_lose_copied_pin_markup_and_numbers() -> None:
    from law.draw import render

    assert render.clean_notes(['<span class="pin">1</span> Merchant name from the QR', "2. Quick amounts", "", "<b></b>",
                               "3 taps to pay"]) == ["Merchant name from the QR", "Quick amounts", "3 taps to pay"]


def test_arrows_may_name_screens_listed_after_them() -> None:
    def screen(ref: str) -> dict[str, Any]:
        return {"op": "mockup", "ref": ref, "x": 0, "y": 0, "html": "<h1>x</h1>"}

    out = actions.check(reply(acts=[screen("home"), {"op": "connect", "from": "home", "to": "scan"}, screen("scan"),
                                    {"op": "delete", "id": "shape:old"}]), {"shape:old"})
    assert out.rejected == [] and [a["op"] for a in out.actions] == ["mockup", "mockup", "connect", "delete"]


def test_the_tng_turn_a_frame_named_as_the_op_and_listed_after_its_contents_is_drawn() -> None:
    """2026-12-11 owner's TnG turn: {"op":"frame"} after the boxes inside it lost the whole process diagram."""
    turn: list[dict[str, Any]] = [
        {"op": "create", "ref": "start", "kind": "ellipse", "x": 100, "y": 1200, "text": "Start", "in": "flow"},
        {"op": "box", "ref": "home", "x": 300, "y": 1200, "text": "Wallet home", "in": "flow"},
        {"op": "frame", "ref": "flow", "x": 0, "y": 1000, "w": 2200, "h": 600, "text": "Top up flow", "color": "blue"},
        {"op": "connect", "from": "start", "to": "home", "text": ""},
    ]
    checked = actions.check(actions.Reply(say="", actions=turn), set())
    assert checked.rejected == []
    assert [(a["op"], a.get("kind"), a.get("ref")) for a in checked.actions] == [
        ("create", "frame", "flow"), ("create", "ellipse", "start"), ("create", "box", "home"),
        ("connect", None, None)]


def test_a_page_goes_first_once_a_turn() -> None:
    turn: list[dict[str, Any]] = [{"op": "create", "ref": "a", "kind": "box", "x": 0, "y": 0}, {"op": "page", "name": "TnG top up"},
            {"op": "page", "name": "Again"}]
    checked = actions.check(actions.Reply(say="", actions=turn), set())
    assert checked.actions[0] == {"op": "page", "name": "TnG top up"} and checked.actions[1]["ref"] == "a"
    assert checked.rejected == [{"action": {"op": "page", "name": "Again"}, "reason": "one page a turn"}]


def _image(ref: str, x: float, y: float, **extra: Any) -> dict[str, Any]:
    return {"op": "image", "ref": ref, "x": x, "y": y, "w": 390, "h": 844, "src": "data:image/png;base64,", **extra}


def test_a_new_drawing_moves_clear_of_the_board_and_keeps_its_layout() -> None:
    board = [{"id": "shape:s1", "kind": "image", "x": 0, "y": 0, "w": 390, "h": 844},
             {"id": "shape:s2", "kind": "image", "x": 650, "y": -100, "w": 390, "h": 844},
             {"id": "shape:a", "kind": "arrow", "x": 0, "y": 5000, "w": 10, "h": 10}]  # arrows do not count
    drawn = [_image("tng1", 100, 50), _image("tng2", 750, 50),
             {"op": "create", "ref": "f", "kind": "frame", "x": 0, "y": 1000, "w": 800, "h": 300},
             {"op": "create", "ref": "b", "kind": "box", "x": 20, "y": 1020, "w": 200, "h": 100, "in": "f"},
             {"op": "connect", "from": "tng1", "to": "tng2", "text": "Next"},
             {"op": "move", "id": "shape:s1", "x": 5, "y": 5}]
    out = actions.clear_of(actions.Checked(say="", actions=drawn, rejected=[]), board).actions
    dy = 844 + actions.CLEAR_GAP - 50  # below the lowest shape (s1 ends at 844), from the drawing's top
    # the drawing's left edge (the frame, x=0) lines up with the board's (x=0), so nothing moves sideways
    assert [(a["x"], a["y"]) for a in out[:4]] == [(100, 50 + dy), (750, 50 + dy), (0, 1000 + dy), (20, 1020 + dy)]
    assert out[4:] == drawn[4:]  # arrows bind to shapes; the owner's own move is untouched


def test_a_frame_with_its_parts_inside_counts_as_a_drawing() -> None:
    board = [{"id": "shape:s1", "kind": "box", "x": 0, "y": 0, "w": 800, "h": 844}]
    drawn = [{"op": "create", "ref": "f", "kind": "frame", "x": 0, "y": 100, "w": 900, "h": 400},
             {"op": "create", "ref": "s", "kind": "ellipse", "x": 100, "y": 200, "w": 150, "h": 80, "in": "f"}]
    out = actions.clear_of(actions.Checked(say="", actions=drawn, rejected=[]), board).actions
    assert [a["y"] for a in out] == [844 + actions.CLEAR_GAP, 944 + actions.CLEAR_GAP]


def test_a_drawing_in_empty_space_a_single_note_or_a_new_page_stays_put() -> None:
    board = [{"id": "shape:s1", "kind": "image", "x": 0, "y": 0, "w": 390, "h": 844}]
    far = [_image("x", 2000, 0)]
    note = [{"op": "create", "ref": "n", "kind": "note", "x": 10, "y": 10, "w": 200, "h": 200}]
    paged = [{"op": "page", "name": "P2"}, _image("x", 0, 0)]
    for drawn in (far, note, paged):
        checked = actions.Checked(say="", actions=drawn, rejected=[])
        assert actions.clear_of(checked, board).actions == drawn


_ARCH = {"title": "Shop", "nodes": [{"id": "web", "label": "Web"}, {"id": "db", "label": "DB", "kind": "database"}],
         "edges": [{"from": "web", "to": "db", "label": "SQL"}]}


def test_an_architecture_spec_is_checked_before_anything_is_drawn() -> None:
    ok = {"op": "architecture", "ref": "arch", "spec": _ARCH}
    bad = {"op": "architecture", "ref": "arch2", "spec": {**_ARCH, "edges": [{"from": "web", "to": "nowhere"}]}}
    gone = {"op": "architecture", "ref": "arch3", "spec": _ARCH, "replace": "shape:missing"}
    checked = actions.check(actions.Reply(say="", actions=[ok, bad, gone]), set())
    assert [a["ref"] for a in checked.actions] == ["arch"]
    reasons = [r["reason"] for r in checked.rejected]
    assert reasons[0] == "spec: edge web -> nowhere: no node nowhere"
    assert reasons[1] == "unknown shape id shape:missing"


def test_a_redrawn_diagram_takes_the_old_ones_place_and_the_old_one_goes() -> None:
    board = [{"id": "shape:old", "kind": "image", "x": 500, "y": 900, "w": 1000, "h": 700},
             {"id": "shape:s", "kind": "image", "x": 0, "y": 0, "w": 390, "h": 844}]
    redraw = {"op": "image", "ref": "a", "x": None, "y": None, "w": 1100, "h": 760, "src": "data:image/png;base64,",
              "name": "architecture: {}", "replace": "shape:old"}
    fresh = {"op": "image", "ref": "b", "x": None, "y": None, "w": 900, "h": 600, "src": "data:image/png;base64,",
             "name": "architecture: {}"}
    out = actions.for_board(actions.clear_of(actions.in_place(
        actions.Checked(say="", actions=[redraw], rejected=[]), board), board)).actions
    assert out == [{**{k: v for k, v in redraw.items() if k != "replace"}, "x": 500.0, "y": 900.0},
                   {"op": "delete", "id": "shape:old"}]
    placed = actions.clear_of(actions.in_place(actions.Checked(say="", actions=[fresh], rejected=[]), board),
                              board).actions[0]
    assert (placed["x"], placed["y"]) == (0.0, 1600 + actions.CLEAR_GAP)  # below the lowest work on the board


def test_the_board_ai_sees_a_diagrams_whole_spec() -> None:
    spec_text = actions.ARCH_PREFIX + "x" * 2000
    text = agent.board_text([agent.Shape(id="shape:a", kind="image", text=spec_text),
                             agent.Shape(id="shape:b", kind="box", text="y" * 2000)], [], "add a cache")
    assert spec_text in text and "y" * 301 not in text
    assert '"op":"architecture"' in agent.SYSTEM and "ARCH_GUIDE" not in agent.SYSTEM


def test_pictures_drawn_in_one_turn_are_stacked_so_none_covers_another() -> None:
    flow = {"op": "image", "ref": "a", "x": 0.0, "y": 0.0, "w": 900.0, "h": 400.0, "src": "data:image/png;base64,AA"}
    chart = {**flow, "ref": "b", "x": 100.0, "y": 300.0, "w": 400.0, "h": 900.0}
    beside = {**flow, "ref": "c", "x": 2000.0, "y": 0.0}
    out = actions.stacked(actions.Checked(say="", actions=[flow, chart, beside], rejected=[])).actions
    assert out[0]["y"] == 0.0 and out[2]["y"] == 0.0  # the first and one clear of it stay where they are
    assert out[1]["y"] == 400.0 + actions.CLEAR_GAP and out[1]["x"] == 100.0  # below the one it would cover
