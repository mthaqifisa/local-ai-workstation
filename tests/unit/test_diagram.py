"""Architecture diagrams (ADR-0038): the spec, the geometry helpers, the checks and the judge's verdict.
Rendering through ELK and Chromium is in tests/integration/test_diagram_render.py."""

from __future__ import annotations

from typing import Any

import pytest

from law.diagram import check, judge, layout, sequence
from law.diagram.layout import Box, GroupBox, Layout, NodeBox, Route
from law.diagram.spec import Block, Edge, Group, Message, Node, Note, Spec, parse, walk


def _spec(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"title": "T", "nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
                            "edges": [{"from": "a", "to": "b"}]}
    return {**base, **extra}


def test_a_minimal_spec_fills_in_the_house_defaults() -> None:
    spec = parse(_spec())
    assert spec.direction == "right" and spec.nodes[0].kind == "service" and spec.edges[0].style == "sync"


@pytest.mark.parametrize(("change", "says"), [
    ({"nodes": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}], "edges": []}, "repeated: a"),
    ({"nodes": [{"id": "a", "label": "A", "group": "g"}], "edges": []}, "no group g"),
    ({"groups": [{"id": "g", "label": "G"}], "nodes": [{"id": "a", "label": "A", "group": "g"}],
      "edges": [{"from": "a", "to": "g"}]}, "connect to a node inside the group"),
    ({"groups": [{"id": "g", "label": "G", "parent": "h"}, {"id": "h", "label": "H", "parent": "g"}],
      "nodes": [{"id": "a", "label": "A", "group": "g"}], "edges": []}, "loop"),
    ({"groups": [{"id": "g", "label": "G"}]}, "nothing in them: g"),
    ({"edges": [{"from": "a", "to": "a"}]}, "itself"),
    ({"nodes": [{"id": "a", "label": "A", "x": 10}], "edges": []}, "Extra inputs"),  # no coordinates, ever
    ({"nodes": [{"id": "a", "label": "A", "kind": "blob"}], "edges": []}, "nodes.0.kind"),
])
def test_a_bad_spec_says_what_to_fix(change: dict[str, Any], says: str) -> None:
    with pytest.raises(ValueError, match=says):
        parse(_spec(**change))


def test_text_wraps_to_two_lines_and_keeps_the_rest_on_the_second() -> None:
    lines = layout.wrap("Transaction API Gateway for the whole mobile estate", layout.LABEL_PX, 160, bold=True)
    assert len(lines) == 2 and lines[0] == "Transaction API" and lines[1].endswith("estate")
    assert layout.text_width("WWW", 10) > layout.text_width("iii", 10)


def test_routes_are_squared_up_and_straight_runs_merged() -> None:
    raw = [(0.0, 10.0), (50.0, 10.5), (50.4, 80.0), (90.0, 80.0), (140.0, 80.0)]
    assert layout._snap(raw) == [(0, 10), (50, 10), (50, 80), (140, 80)]


def _node(nid: str, x: float, y: float, group: str | None = None) -> NodeBox:
    return NodeBox(Node(id=nid, label=nid, group=group), Box(x, y, 100, 120), [nid], [])


def _lay(nodes: list[NodeBox], routes: list[Route] | None = None, groups: list[GroupBox] | None = None) -> Layout:
    gs = [g.group for g in groups or []]
    spec = Spec(title="T", nodes=[n.node for n in nodes], groups=gs,
                edges=[r.edge for r in routes or []])
    return Layout(spec=spec, width=800, height=600, top=80, nodes=nodes, groups=groups or [], routes=routes or [])


def test_a_clean_layout_passes() -> None:
    a, b = _node("a", 0, 100), _node("b", 300, 100)
    edge = Edge.model_validate({"from": "a", "to": "b", "label": "REST"})
    assert check.problems(_lay([a, b], [Route(edge, [(100, 138), (300, 138)], Box(160, 128, 60, 20))])) == []


def test_overlaps_flows_through_parts_and_covered_parts_are_problems() -> None:
    a, b, c = _node("a", 0, 100), _node("b", 60, 150), _node("c", 500, 100)
    through = Route(Edge.model_validate({"from": "a", "to": "c", "label": "x"}), [(100, 180), (500, 180)],
                    Box(50, 150, 40, 20))
    out = check.problems(_lay([a, b, c], [through]))
    assert "a and b overlap" in out
    assert "flow a -> c runs through b" in out
    assert any(p.startswith("the label of a -> c covers") for p in out)


def test_groups_hold_their_members_and_flows_keep_off_other_panels_and_titles() -> None:
    a, b, c = _node("a", 40, 140, "g"), _node("b", 600, 140), _node("c", 600, 500)
    g = GroupBox(Group(id="g", label="Ingest"), Box(0, 80, 200, 220), 0)
    over = Route(Edge.model_validate({"from": "b", "to": "c"}), [(600, 200), (100, 200), (100, 560), (600, 560)],
                 None)
    out = check.problems(_lay([a, b, c], [over], [g]))
    assert "flow b -> c runs over group g, which neither end is in" in out
    assert not any("crosses the title" in p for p in out)  # it passes below the title band
    down = Route(Edge.model_validate({"from": "b", "to": "a"}), [(600, 40), (100, 40), (100, 140)], None)
    assert "flow b -> a crosses the title of group g" in check.problems(_lay([a, b, c], [down], [g]))
    outside = _node("a", 300, 140, "g")
    assert "a sticks out of its group g" in check.problems(_lay([outside, b, c], [], [g]))


def test_a_diagram_too_long_for_its_width_is_sent_back() -> None:
    a = _node("a", 0, 100)
    lay = _lay([a])
    lay.width, lay.height = 4000, 500
    out = check.problems(lay)
    assert any("too big to read" in p for p in out) and any("direction: down" in p for p in out)


def test_the_verdict_needs_every_criterion_at_the_bar() -> None:
    good = judge.parse('```json\n{"scores": {"flow": 5, "layout": 4, "labels": 5, "grouping": 4, "finish": 5, '
                       '"fidelity": 5}, "problems": [], "summary": "ok"}\n```')
    assert good.passed
    short = judge.parse('{"scores": {"flow": 5, "layout": 3}, "problems": ["cramped"], "summary": "no"}')
    assert not short.passed and short.scores["labels"] == 0 and short.problems == ["cramped"]
    with pytest.raises(ValueError):
        judge.parse("looks great")


def test_the_report_comes_from_the_raw_results() -> None:
    ok = judge.CaseResult("cdc", scores=dict.fromkeys(judge.CRITERIA, 5), passed=True)
    bad = judge.CaseResult("k8s", problems=["a and b overlap"], scores=dict.fromkeys(judge.CRITERIA, 4))
    text = judge.report([ok, bad])
    assert text.startswith("# Architecture diagram eval: 1/2 passed")
    assert "| k8s | 1 problem(s) |" in text and "- check: a and b overlap" in text


def test_arrows_on_one_side_of_a_tile_get_their_own_points_centred_on_it() -> None:
    assert layout._spread(1, layout.TILE) == [layout.TILE / 2]
    three = layout._spread(3, layout.TILE)
    assert three == [layout.TILE / 2 - layout.PORT_GAP, layout.TILE / 2, layout.TILE / 2 + layout.PORT_GAP]
    many = layout._spread(9, layout.TILE)  # squeezed to stay on the tile, never off its corners
    assert many[0] >= 10 and many[-1] <= layout.TILE - 10 and len(set(many)) == 9


def test_with_first_positions_each_flow_has_its_own_port_ordered_by_its_other_end() -> None:
    spec = parse({"title": "T", "nodes": [{"id": "bus", "label": "Bus"}, {"id": "a", "label": "A"},
                                          {"id": "b", "label": "B"}],
                  "edges": [{"from": "bus", "to": "a"}, {"from": "bus", "to": "b"}]})
    g, _ = layout.graph(spec, where={"bus": (0, 100), "a": (300, 300), "b": (300, 0)})
    bus = next(c for c in g["children"] if c["id"] == "bus")
    y = {p["id"]: p["y"] for p in bus["ports"]}
    to_a, to_b = (y[e["sources"][0]] for e in g["edges"])
    assert to_b < to_a  # b is above a, so its arrow leaves higher: their own ports, no shared stem


def _flow(**change: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"type": "flow", "title": "Pay", "nodes": [
        {"id": "s", "label": "Scan", "shape": "start"}, {"id": "ok", "label": "Valid?", "shape": "decision"},
        {"id": "y", "label": "Paid", "shape": "end"}, {"id": "n", "label": "Declined", "shape": "end"}],
        "edges": [{"from": "s", "to": "ok"}, {"from": "ok", "to": "y", "label": "Yes"},
                  {"from": "ok", "to": "n", "label": "No"}]}
    return {**base, **change}


@pytest.mark.parametrize(("change", "message"), [
    ({"groups": [{"id": "a", "label": "A"}, {"id": "b", "label": "B", "parent": "a"}],
      "nodes": [{**n, "group": "b"} for n in _flow()["nodes"]]}, "cannot nest"),
    ({"edges": [{"from": "y", "to": "ok"}]}, "is an end"),
    ({"type": "architecture"}, "shape is for type: flow"),
])
def test_flow_rules_say_what_to_fix(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse(_flow(**change))


def test_with_swimlanes_every_step_needs_a_lane_and_a_decision_has_three_branches_at_most() -> None:
    lanes = _flow(groups=[{"id": "u", "label": "User"}],
                  nodes=[*_flow()["nodes"][:3], {"id": "n", "label": "Declined", "shape": "end", "group": "u"}])
    with pytest.raises(ValueError, match="every step needs a group"):
        parse(lanes)
    many = _flow(nodes=[*_flow()["nodes"], *({"id": f"x{i}", "label": "X", "shape": "end"} for i in range(2))],
                 edges=[*_flow()["edges"], {"from": "ok", "to": "x0"}, {"from": "ok", "to": "x1"}])
    with pytest.raises(ValueError, match="at most 3"):
        parse(many)


def test_a_decision_branches_from_its_tips_first_ahead_then_to_the_side_its_target_is() -> None:
    spec = parse(_flow(direction="down"))
    ok = next(n for n in spec.nodes if n.id == "ok")
    w, h, _, _ = layout._flow_size(ok)
    where = {"s": (100.0, 0.0), "ok": (100.0, 100.0), "y": (100.0, 200.0), "n": (20.0, 200.0)}
    tips = {i: (x, y, side) for _, i, x, y, side in layout._ports(spec, ok, w, h, where) if _ == "out"}
    assert tips[1] == (w / 2 - 0.5, h - 1, "SOUTH")  # Yes: straight on
    assert tips[2] == (0.0, h / 2 - 0.5, "WEST")  # No: the side its target is on
    ins = [p for p in layout._ports(spec, ok, w, h, where) if p[0] == "in"]
    assert ins == [("in", 0, w / 2 - 0.5, 0, "NORTH")]  # in at the top tip


def test_flow_shapes_hold_their_text() -> None:
    long = Node(id="d", label="Has the daily cashback cap been reached?", shape="decision")
    w, h, label, _ = layout._flow_size(long)
    tw = max(layout.text_width(s, layout.FLOW_PX, True) for s in label)
    th = len(label) * layout.FLOW_LH
    assert (tw / 2) / (w / 2) + (th / 2) / (h / 2) < 1  # the text block fits inside the diamond
    pill = Node(id="e", label="Show the receipt and the cashback", shape="end")
    w, h, label, _ = layout._flow_size(pill)
    assert max(layout.text_width(s, layout.FLOW_PX, True) for s in label) <= w - h  # clear of the round ends


def test_lanes_put_each_step_in_its_own_band_and_stack_steps_that_would_meet() -> None:
    spec = parse(_flow(groups=[{"id": "a", "label": "App"}, {"id": "b", "label": "Bank"}],
                       nodes=[{**n, "group": "a" if n["id"] in ("s", "n") else "b"} for n in _flow()["nodes"]]))
    laid = {"children": [{"id": i, "x": x, "y": 0, "width": 120, "height": 50}
                         for i, x in (("s", 0), ("ok", 200), ("y", 400), ("n", 400))]}
    at, where = layout._plan_lanes(spec, laid)
    assert at["s"][1] == at["n"][1] == layout.LANE_PAD  # lane a
    assert at["y"][1] > at["s"][1] + 50 + 2 * layout.LANE_PAD  # lane b, below a with room for both pads
    assert at["ok"][0] == 200 and where["ok"] == (260, at["ok"][1] + 25)


def test_a_detour_becomes_an_l_when_the_l_is_clear() -> None:
    up_over_down = [(100.0, 300.0), (100.0, 50.0), (250.0, 50.0), (250.0, 150.0), (300.0, 150.0)]
    assert layout._straighten(up_over_down, []) == [(100.0, 300.0), (100.0, 150.0), (300.0, 150.0)]
    blocked = [Box(80, 120, 60, 60)]
    assert layout._straighten(up_over_down, blocked) == up_over_down


def _sequence(*steps: dict[str, Any], **extra: Any) -> dict[str, Any]:
    nodes = [{"id": "app", "label": "App", "kind": "client"}, {"id": "api", "label": "API"},
             {"id": "db", "label": "Ledger", "kind": "ledger"}]
    return {"type": "sequence", "title": "T", "nodes": nodes, "steps": list(steps), **extra}


def test_a_sequence_reads_its_messages_notes_and_blocks_in_order() -> None:
    spec = parse(_sequence(
        {"from": "app", "to": "api", "label": "POST /pay", "payload": ["amount: 25.00"]},
        {"block": "alt", "label": "Valid", "steps": [{"from": "api", "to": "app", "label": "201", "style": "reply"}],
         "else": [{"label": "Invalid", "steps": [{"from": "api", "to": "app", "label": "409", "style": "reply"}]}]},
        {"note": "Credited later", "over": ["api", "db"]}))
    kinds = [(type(s).__name__, depth) for s, depth in walk(spec.steps)]
    assert kinds == [("Message", 0), ("Block", 0), ("Message", 1), ("Message", 1), ("Note", 0)]
    first = spec.steps[0]
    assert isinstance(first, Message) and first.style == "sync" and first.payload == ["amount: 25.00"]
    assert isinstance(spec.steps[1], Block) and isinstance(spec.steps[2], Note)


@pytest.mark.parametrize(("spec", "says"), [
    (_sequence({"from": "app", "to": "web", "label": "x"}), "no participant web"),
    (_sequence({"note": "n", "over": ["nobody"]}, {"from": "app", "to": "api", "label": "x"}), "no participant"),
    (_sequence(), "needs steps"),
    (_sequence({"note": "n", "over": ["app"]}), "at least one message"),
    (_sequence({"from": "app", "to": "api", "label": "x"}, edges=[{"from": "app", "to": "api"}]), "not edges"),
    (_sequence({"from": "app", "to": "api", "label": "x", "payload": ["y" * 57]}), "payload"),
    (_sequence({"block": "loop", "label": "a", "steps": [{"block": "opt", "label": "b", "steps": [
        {"block": "par", "label": "c", "steps": [{"from": "app", "to": "api", "label": "x"}]}]}]}), "nest at most"),
    ({"title": "T", "nodes": [{"id": "a", "label": "A"}], "steps": [{"from": "a", "to": "a", "label": "x"}]},
     "steps are for type: sequence"),
    ({**_sequence({"from": "app", "to": "api", "label": "x"}),
      "nodes": [{"id": f"p{i}", "label": "P"} for i in range(9)]}, "at most 8"),
])
def test_a_sequence_spec_says_what_is_wrong(spec: dict[str, Any], says: str) -> None:
    with pytest.raises(ValueError, match=says):
        parse(spec)


def test_sequence_columns_leave_room_for_every_label_and_payload_between_their_lifelines() -> None:
    long = "x" * 50
    spec = parse(_sequence({"from": "app", "to": "db", "label": "Write", "payload": [f"key: {long}"]},
                           {"from": "api", "to": "api", "label": "A self call with a long label"}))
    cols = {h.id: h for h in sequence.heads(spec)}
    card = sequence.mono_width(f"key: {long}", sequence.PAY_PX) + 24
    assert cols["db"].cx - cols["app"].cx >= card + 2 * sequence.SPAN_PAD
    self_room = sequence.SELF_W + 10 + layout.text_width("A self call with a long label", sequence.MSG_PX, True)
    assert cols["db"].cx - cols["api"].cx >= self_room
    assert cols["app"].cx < cols["api"].cx < cols["db"].cx


def test_a_label_on_another_flows_line_moves_onto_its_own_route_and_the_check_catches_one_that_stays() -> None:
    a, b, c, d = _node("a", 0, 0), _node("b", 0, 400), _node("c", 400, 0), _node("d", 400, 400)
    across = Route(Edge.model_validate({"from": "a", "to": "d", "label": "Feed"}),
                   [(50, 200), (450, 200), (450, 400)], Box(380, 210, 60, 20))
    down = Route(Edge.model_validate({"from": "c", "to": "b", "label": "Publish"}),
                 [(250, 100), (250, 400)], Box(220, 190, 60, 20))  # sits on the Feed line
    lay = _lay([a, b, c, d], [across, down])
    assert any("covers the flow a -> d" in p for p in check.problems(lay))
    layout._unclash(lay)
    assert down.label is not None and not any(down.label.overlaps(s) for s in layout.strokes(across.points))
    assert abs(down.label.x + down.label.w / 2 - 250) < 1  # still on its own line
    assert not any("covers the flow" in p for p in check.problems(lay))
