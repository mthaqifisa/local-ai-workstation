"""Size every part of an architecture diagram from its text, lay it out with ELK and read the result back
(ADR-0038). elkjs runs in Node (elk_layout.mjs); everything else is here, so it is typed and tested in Python."""

from __future__ import annotations

import functools
import itertools
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from law.diagram import icons
from law.diagram.spec import Edge, Group, Node, Spec

FONT = "'Helvetica Neue', Helvetica, Arial, sans-serif"
TILE = 76  # icon tile, square
ICON = 38
LABEL_PX, LABEL_LH = 14.0, 18
TECH_PX, TECH_LH = 12.0, 15
ITEM_PX, ITEM_H, ITEM_GAP = 11.0, 18, 4
EDGE_PX, EDGE_H = 11.5, 20
GROUP_PX = 15.0
TITLE_PX, SUBTITLE_PX = 26.0, 14.0
TEXT_W = 160  # the widest a node's text block wraps to
GAP_TILE_TEXT = 10
MARGIN = 28
GROUP_TOP = 50  # room for a group's title
LEGEND_H = 34
TIMEOUT_S = 60
# Flows (type: flow): the text sits inside the shape.
FLOW_PX, FLOW_LH = 13.5, 17
FLOW_TECH_PX, FLOW_TECH_LH = 11.5, 14
STEP_TEXT_W, DECISION_TEXT_W = 150, 112
LANE_PX = 14.0
LANE_PAD = 30  # between a lane's edge and its steps
LANE_GAP = 24  # added between the steps of two neighbouring lanes
TRACK_GAP = 36  # between two steps one above the other in a lane
LANE_HEAD_H = 52  # top to bottom, lanes are columns under a header row

# Helvetica advance widths per 1000 em for printable ASCII (Adobe's published metrics); Helvetica Neue and Arial are
# within a few percent, and every fit is checked in the real browser when the PNG is made (law.diagram.render).
_W = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556, 556, 556,
      556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667,
      556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556,
      556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722,
      500, 500, 500, 334, 260, 334, 584]


def text_width(text: str, px: float, bold: bool = False) -> float:
    units = sum(_W[ord(c) - 32] if 32 <= ord(c) < 127 else 600 for c in text)
    return units / 1000 * px * (1.08 if bold else 1.0) * 1.04  # Helvetica Neue runs a little wider


def wrap(text: str, px: float, width: float, bold: bool = False, max_lines: int = 2) -> list[str]:
    """Greedy word wrap; the last line keeps whatever is left (the checks flag one that does not fit)."""
    words = text.split()
    lines: list[str] = []
    line = ""
    for i, word in enumerate(words):
        trial = f"{line} {word}".strip()
        if not line or text_width(trial, px, bold) <= width:
            line = trial
            continue
        lines.append(line)
        if len(lines) == max_lines - 1:
            line = " ".join(words[i:])
            break
        line = word
    if line:
        lines.append(line)
    return lines


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float

    def overlaps(self, o: Box, pad: float = 0) -> bool:
        return (self.x < o.x + o.w + pad and o.x < self.x + self.w + pad and self.y < o.y + o.h + pad
                and o.y < self.y + self.h + pad)

    def contains(self, o: Box) -> bool:
        return self.x <= o.x and self.y <= o.y and o.x + o.w <= self.x + self.w and o.y + o.h <= self.y + self.h


@dataclass
class NodeBox:
    node: Node
    box: Box
    label: list[str]
    tech: list[str]

    @property
    def tile(self) -> Box:
        return Box(self.box.x + (self.box.w - TILE) / 2, self.box.y, TILE, TILE)

    @property
    def text_h(self) -> float:
        """A flow shape's text block height."""
        return len(self.label) * FLOW_LH + len(self.tech) * FLOW_TECH_LH


@dataclass
class GroupBox:
    group: Group
    box: Box
    depth: int


@dataclass
class Route:
    edge: Edge
    points: list[tuple[float, float]]
    label: Box | None


@dataclass
class Layout:
    spec: Spec
    width: float
    height: float
    top: float  # where the drawing starts below the title
    nodes: list[NodeBox] = field(default_factory=list)
    groups: list[GroupBox] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    legend: list[str] = field(default_factory=list)  # edge styles to explain
    head: float = 0  # a flow's swimlanes: the header's depth (0: no lanes)


def _flow_size(n: Node) -> tuple[float, float, list[str], list[str]]:
    """A flow shape sized to hold its text: a diamond twice the text block, so the text clears its sides."""
    room = DECISION_TEXT_W if n.form == "decision" else STEP_TEXT_W
    label = wrap(n.label, FLOW_PX, room, bold=True, max_lines=3)
    tech = wrap(n.tech, FLOW_TECH_PX, room) if n.tech else []
    tw = max([text_width(s, FLOW_PX, True) for s in label] + [text_width(s, FLOW_TECH_PX) for s in tech])
    th = len(label) * FLOW_LH + len(tech) * FLOW_TECH_LH
    if n.form == "decision":
        w, h = max(150, 2 * tw + 40), max(92, 2 * th + 36)
    elif n.form in ("start", "end"):  # the round ends take half the height each side
        h = max(46, th + 22)
        w = max(120, tw + h + 14)
    elif n.form == "data":
        w, h = max(140, tw + 60), max(54, th + 26)
    else:
        w, h = max(140, tw + 36), max(56, th + 28)
    return round(w), round(h), label, tech


def _node_size(n: Node, flow: bool = False) -> tuple[float, float, list[str], list[str]]:
    if flow:
        return _flow_size(n)
    label = wrap(n.label, LABEL_PX, TEXT_W, bold=True)
    tech = wrap(n.tech, TECH_PX, TEXT_W) if n.tech else []
    widths = [text_width(s, LABEL_PX, True) for s in label] + [text_width(s, TECH_PX) for s in tech]
    widths += [text_width(i, ITEM_PX) + 20 for i in n.items]
    w = max([TILE + 24, *(x + 8 for x in widths)])
    h = TILE + GAP_TILE_TEXT + len(label) * LABEL_LH + len(tech) * TECH_LH
    if n.items:
        h += 6 + len(n.items) * (ITEM_H + ITEM_GAP)
    return round(w), round(h), label, tech


PANEL_PAD = 26
CLEAR = 18  # in a flat layout, kept free around each panel so flows and their labels pass clear of it
WIDE = 2.4  # wider than this (w/h), a flat wrapped layout is tried too
TARGET_ASPECT = 1.7


PORT_GAP = 16  # between two arrows on one side of a tile


def _spread(k: int, length: float) -> list[float]:
    """Where k arrows meet one side of a tile, centred on it."""
    if k <= 1:
        return [length / 2]
    gap = min(PORT_GAP, (length - 20) / (k - 1))
    return [length / 2 + (i - (k - 1) / 2) * gap for i in range(k)]


def _ports(spec: Spec, n: Node, w: float, h: float, where: dict[str, tuple[float, float]] | None) \
        -> list[tuple[str, int, float, float, str]]:
    """Each arrow's point on a node as (side, edge index, x, y, ELK side). An architecture tile and a flow step: one
    shared point a side on the first pass, then a point per arrow ordered by where its other end is. A flow's start,
    end and data shapes: one point a side, on the outline. A decision: arrows come in at one tip; its first branch
    leaves from the tip straight ahead and the others from the side tips, each on the side its target is."""
    right = spec.direction == "right"
    flow = spec.type == "flow"
    axis = 1 if right else 0
    elk_in, elk_out = ("WEST", "EAST") if right else ("NORTH", "SOUTH")
    out: list[tuple[str, int, float, float, str]] = []

    def at(side: str, pos: float) -> tuple[float, float]:
        if right:
            return (0 if side == "in" else w - 1), pos - 0.5
        return pos - 0.5, (0 if side == "in" else h - 1)

    for side in ("in", "out"):
        mine = [i for i, e in enumerate(spec.edges) if (e.to if side == "in" else e.from_) == n.id]
        if not mine:
            continue
        elk = elk_in if side == "in" else elk_out
        length = (h if right else w) if flow else TILE
        offset = 0.0 if flow or right else (w - TILE) / 2
        if flow and n.form == "decision" and side == "out":
            out += _branches(mine, n, w, h, right, where, spec)
            continue
        if where is not None and not (flow and n.form != "step"):
            mine.sort(key=lambda i: where[spec.edges[i].from_ if side == "in" else spec.edges[i].to][axis])
            for pos, i in zip(_spread(len(mine), length), mine, strict=True):
                out.append((side, i, *at(side, offset + pos), elk))
        else:
            x, y = at(side, offset + length / 2)
            out += [(side, i, x, y, elk) for i in mine]
    return out


def _branches(mine: list[int], n: Node, w: float, h: float, right: bool,
              where: dict[str, tuple[float, float]] | None, spec: Spec) -> list[tuple[str, int, float, float, str]]:
    ahead = (w - 1, h / 2 - 0.5, "EAST") if right else (w / 2 - 0.5, h - 1, "SOUTH")
    low = (w / 2 - 0.5, 0.0, "NORTH") if right else (0.0, h / 2 - 0.5, "WEST")
    high = (w / 2 - 0.5, h - 1, "SOUTH") if right else (w - 1, h / 2 - 0.5, "EAST")
    first, rest = mine[0], mine[1:]
    out = [("out", first, *ahead)]
    if where is None:
        tips = [high, low]
    else:
        axis = 1 if right else 0
        rest.sort(key=lambda i: where[spec.edges[i].to][axis])
        me = where[n.id][axis]
        tips = [low, high] if len(rest) == 2 else [low if where[spec.edges[rest[0]].to][axis] < me else high]
    out += [("out", i, *tip) for i, tip in zip(rest, tips, strict=False)]
    return out


def graph(spec: Spec, flat: bool = False, where: dict[str, tuple[float, float]] | None = None,
          at: dict[str, tuple[float, float]] | None = None) \
        -> tuple[dict[str, Any], dict[str, tuple[list[str], list[str]]]]:
    """The ELK graph for a spec, and each node's wrapped lines. where: each node's centre from a first layout; with
    it every arrow gets its own port on the tile, ordered by where its other end is, so no two arrows share a stem
    (judge, 2026-12-11: metrics flows seemed to branch off the gRPC arrow). flat: no group containers; every node
    sits at the top level with room kept around it for its group's panel, so ELK may wrap a long flow into rows.
    at: a flow's planned top-left corners (swimlanes), which ELK keeps (its interactive strategies)."""
    right = spec.direction == "right"
    flow = spec.type == "flow"
    lines: dict[str, tuple[list[str], list[str]]] = {}
    port_of: dict[tuple[str, int], str] = {}

    def node_json(n: Node) -> dict[str, Any]:
        w, h, label, tech = _node_size(n, flow)
        lines[n.id] = (label, tech)
        ports: list[dict[str, Any]] = []
        seen: dict[tuple[float, float], str] = {}
        for side, i, x, y, elk in _ports(spec, n, w, h, where):
            pid = seen.get((x, y)) or f"{n.id}.{side}.{len(ports)}"
            if (x, y) not in seen:
                seen[(x, y)] = pid
                ports.append({"id": pid, "x": x, "y": y, "width": 1, "height": 1,
                              "layoutOptions": {"elk.port.side": elk}})
            port_of[(side, i)] = pid
        opts = {"elk.portConstraints": "FIXED_POS"}
        if flat and n.group is not None:
            pad = PANEL_PAD + CLEAR
            opts["elk.margins"] = f"[top={GROUP_TOP + CLEAR},left={pad},bottom={pad},right={pad}]"
        out: dict[str, Any] = {"id": n.id, "width": w, "height": h, "ports": ports, "layoutOptions": opts}
        if at is not None:
            out["x"], out["y"] = at[n.id]
        return out

    def group_json(g: Group) -> dict[str, Any]:
        kids = [group_json(c) for c in spec.groups if c.parent == g.id]
        kids += [node_json(n) for n in spec.nodes if n.group == g.id]
        min_w = text_width(g.label, GROUP_PX, True) + 48
        # Top to bottom, flows enter a panel at the middle of its top edge: its title sits at the left, and its
        # contents start to the right of the title so no flow crosses it.
        left = 26 if right else round(text_width(g.label, GROUP_PX, True)) + 44
        return {"id": g.id, "children": kids, "layoutOptions": {
            "elk.padding": f"[top={GROUP_TOP},left={left},bottom=26,right=26]",
            "elk.nodeSize.constraints": "MINIMUM_SIZE", "elk.nodeSize.minimum": f"({min_w:.0f}, 120)"}}

    if flat or flow:  # a flow's groups are lanes, drawn after (_lanes)
        children = [node_json(n) for n in spec.nodes]
    else:
        children = [group_json(g) for g in spec.groups if g.parent is None]
        children += [node_json(n) for n in spec.nodes if n.group is None]
    forms = {n.id: n.form for n in spec.nodes}
    edges = []
    for i, e in enumerate(spec.edges):
        edge: dict[str, Any] = {"id": f"e{i}", "sources": [port_of[("out", i)]], "targets": [port_of[("in", i)]]}
        # ELK will not wrap a graph whose edges carry labels, and keeping places (at) it puts their dummies at the
        # top: then they are placed after, in _chip
        if e.label and not flat and at is None:
            edge["labels"] = [{"id": f"e{i}.l", "text": e.label, "width": round(text_width(e.label, EDGE_PX)) + 14,
                               "height": EDGE_H}]
            if flow and forms[e.from_] == "decision":  # Yes / No by the decision, where the branch starts
                edge["labels"][0]["layoutOptions"] = {"elk.edgeLabels.placement": "TAIL"}
        edges.append(edge)
    root: dict[str, Any] = {"id": "root", "children": children, "edges": edges, "layoutOptions": {
        "elk.algorithm": "layered", "elk.direction": "RIGHT" if right else "DOWN",
        "elk.hierarchyHandling": "INCLUDE_CHILDREN", "elk.edgeRouting": "ORTHOGONAL",
        "elk.spacing.nodeNode": "44", "elk.layered.spacing.nodeNodeBetweenLayers": "40",
        "elk.layered.spacing.edgeNodeBetweenLayers": "28", "elk.spacing.edgeNode": "26",
        "elk.spacing.edgeEdge": "16", "elk.layered.spacing.edgeEdgeBetweenLayers": "16",
        "elk.spacing.edgeLabel": "4", "elk.edgeLabels.placement": "CENTER",
        "elk.layered.nodePlacement.strategy": "NETWORK_SIMPLEX",
        "elk.layered.considerModelOrder.strategy": "NODES_AND_EDGES",
        "elk.spacing.componentComponent": "60",
        "org.eclipse.elk.json.shapeCoords": "ROOT", "org.eclipse.elk.json.edgeCoords": "ROOT",
        "elk.padding": "[top=0,left=0,bottom=0,right=0]"}}
    if at is not None:
        root["layoutOptions"].update({k: "INTERACTIVE" for k in (
            "elk.layered.layering.strategy", "elk.layered.crossingMinimization.strategy",
            "elk.layered.nodePlacement.strategy", "elk.layered.cycleBreaking.strategy")})
    widest = max((text_width(e.label, EDGE_PX) + 14 for e in spec.edges if e.label), default=0)
    gap = round(max(40, widest + 36))  # room for the widest label chip between two columns (labels placed by LAW)
    if at is not None:  # top to bottom a label between two rows needs only its height
        rows = gap if right else 2 * EDGE_H + 40
        root["layoutOptions"]["elk.layered.spacing.nodeNodeBetweenLayers"] = str(rows)
    if flat:
        root["layoutOptions"].update({"elk.layered.wrapping.strategy": "MULTI_EDGE",
                                      "elk.aspectRatio": str(TARGET_ASPECT),
                                      "elk.layered.wrapping.additionalEdgeSpacing": "56",
                                      "elk.layered.spacing.nodeNodeBetweenLayers": str(gap)})
    return root, lines


def run_elk(g: dict[str, Any]) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("Node.js is not installed (it comes with the brew step)")
    script = Path(__file__).with_name("elk_layout.mjs")
    env = {"PATH": str(Path(node).parent), "LAW_DIAGRAM_MODULES": str(icons.modules())}
    res = subprocess.run([node, str(script)], input=json.dumps(g), capture_output=True, text=True, env=env,
                         timeout=TIMEOUT_S, check=False)
    if res.returncode != 0:
        detail = res.stderr.strip() or f"exit {res.returncode}"
        if "Cannot find module" in detail:
            detail = "the layout engine is not installed (`law install --only diagram-tools`)"
        raise RuntimeError(f"layout failed: {detail}")
    out: dict[str, Any] = json.loads(res.stdout)
    return out


def lay_out(spec: Spec) -> Layout:
    """The best of a few layouts by the checks (law.diagram.check): grouped, with a port per arrow, then with shared
    ports; when the grouped one runs long and no group is nested, wrapped into rows too. Fewest problems wins; then,
    among long flows, the squarer; then the earlier (preferred) style."""
    from law.diagram import check

    if spec.type == "flow":
        tries = [_lay_out_flow(spec, ports=True)]
        if check.problems(tries[0]):
            tries.append(_lay_out_flow(spec, ports=False))
        return min(tries, key=lambda lay: len(check.problems(lay)))
    tries = [_lay_out(spec, flat=False, ports=True)]
    nested = any(g.parent for g in spec.groups)
    long = tries[0].width / tries[0].height > WIDE
    if check.problems(tries[0]) or long:
        tries.append(_lay_out(spec, flat=False, ports=False))
    if long and not nested:
        tries += [_lay_out(spec, flat=True, ports=True), _lay_out(spec, flat=True, ports=False)]

    def rank(i: int) -> tuple[int, float, int]:
        lay = tries[i]
        aspect = abs(lay.width / lay.height - TARGET_ASPECT) if long else 0.0
        return len(check.problems(lay)), round(aspect, 1), i

    return tries[min(range(len(tries)), key=rank)]


def _snap(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Square up a route: ELK's ports sit half a pixel off the line; drop the jogs and the points in between."""
    pts = [(round(x), round(y)) for x, y in points]
    for i in range(1, len(pts)):
        (x0, y0), (x1, y1) = pts[i - 1], pts[i]
        if abs(y1 - y0) <= 2 and abs(x1 - x0) > 2:
            pts[i] = (x1, y0)
        elif abs(x1 - x0) <= 2 and abs(y1 - y0) > 2:
            pts[i] = (x0, y1)
    out: list[tuple[float, float]] = []
    for p in pts:
        if out and p == out[-1]:
            continue
        if len(out) >= 2 and (out[-2][0] == out[-1][0] == p[0] or out[-2][1] == out[-1][1] == p[1]):
            out[-1] = p
            continue
        out.append(p)
    return out


def _centres(laid: dict[str, Any]) -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}

    def walk(items: list[dict[str, Any]]) -> None:
        for it in items:
            out[it["id"]] = (it["x"] + it["width"] / 2, it["y"] + it["height"] / 2)
            walk(it.get("children", []))

    walk(laid.get("children", []))
    return out


def _lay_out(spec: Spec, flat: bool, ports: bool = True) -> Layout:
    g, lines = graph(spec, flat)
    laid = run_elk(g)
    if spec.edges and ports:  # again, with a port per arrow, ordered by where the first layout put the other ends
        g, lines = graph(spec, flat, _centres(laid))
        laid = run_elk(g)
    out = _read(spec, laid, lines, flat)
    _fit(out)
    return out


def _lay_out_flow(spec: Spec, ports: bool) -> Layout:
    """A flow: laid out once to find the order of the steps; with swimlanes, each step is then moved into its lane
    and ELK lays it out again keeping those places; the lanes are drawn round what it made."""
    g, lines = graph(spec)
    laid = run_elk(g)
    where = _centres(laid)
    at = None
    if spec.groups:
        at, where = _plan_lanes(spec, laid)
    if (spec.edges and ports) or at is not None:
        g, lines = graph(spec, where=where if ports else None, at=at)
        laid = run_elk(g)
    out = _read(spec, laid, lines, flat=False, chips=at is not None)
    if spec.groups:
        _lanes(out)
    _fit(out)
    return out


def _plan_lanes(spec: Spec, laid: dict[str, Any]) \
        -> tuple[dict[str, tuple[float, float]], dict[str, tuple[float, float]]]:
    """Where each step goes in its lane: along the flow where the first layout put it, across it in its lane's band;
    two steps that would sit on top of each other in one lane get a track each. Returns top-left corners and
    centres."""
    right = spec.direction == "right"
    boxes = {c["id"]: c for c in laid.get("children", [])}

    def along(c: dict[str, Any]) -> tuple[float, float]:
        return (c["x"], c["width"]) if right else (c["y"], c["height"])

    def across(c: dict[str, Any]) -> tuple[float, float]:
        return (c["y"], c["height"]) if right else (c["x"], c["width"])

    def apart(a: dict[str, Any], b: dict[str, Any]) -> bool:
        (a0, a1), (b0, b1) = along(a), along(b)
        return a0 + a1 + 30 <= b0 or b0 + b1 + 30 <= a0

    at: dict[str, tuple[float, float]] = {}
    where: dict[str, tuple[float, float]] = {}
    start = 0.0
    for g in spec.groups:
        members = sorted((boxes[n.id] for n in spec.nodes if n.group == g.id), key=lambda c: across(c)[0])
        tracks: list[list[dict[str, Any]]] = []
        for c in members:
            home = next((t for t in tracks if all(apart(c, o) for o in t)), None)
            if home is None:
                tracks.append([c])
            else:
                home.append(c)
        pos = start + LANE_PAD
        for t in tracks:
            size = max(across(c)[1] for c in t)
            for c in t:
                cross = pos + (size - across(c)[1]) / 2
                x, y = (along(c)[0], cross) if right else (cross, along(c)[0])
                at[c["id"]] = (x, y)
                where[c["id"]] = (x + c["width"] / 2, y + c["height"] / 2)
            pos += size + TRACK_GAP
        start = pos - TRACK_GAP + 2 * LANE_PAD + LANE_GAP
    return at, where


def lane_head(spec: Spec) -> float:
    """Left to right, the width of the lane header column, from the longest lane name."""
    widest = max((text_width(s, LANE_PX, True) for g in spec.groups for s in wrap(g.label, LANE_PX, 130, True, 3)),
                 default=0)
    return max(96.0, round(widest + 32))


def _lanes(lay: Layout) -> None:
    """Swimlanes round a flow laid out in them: bands across the flow, edge to edge, each with a header; the line
    between two lanes goes where no flow runs along it and no label sits on it."""
    spec = lay.spec
    right = spec.direction == "right"
    lay.head = lane_head(spec) if right else LANE_HEAD_H

    def across(b: Box) -> tuple[float, float]:
        return (b.y, b.y + b.h) if right else (b.x, b.x + b.w)

    def along(b: Box) -> tuple[float, float]:
        return (b.x, b.x + b.w) if right else (b.y, b.y + b.h)

    labels = [r.label for r in lay.routes if r.label is not None]
    points = [p for r in lay.routes for p in r.points]
    a, c = (0, 1) if right else (1, 0)  # index of the along and the across coordinate of a point
    flat_runs = [p[c] for r in lay.routes for p, q in itertools.pairwise(r.points) if abs(p[c] - q[c]) < 0.5]
    spans = [[across(n.box) for n in lay.nodes if n.node.group == g.id] for g in spec.groups]
    lo = [min(s[0] for s in sp) for sp in spans]
    hi = [max(s[1] for s in sp) for sp in spans]
    every = [across(b) for b in labels] + [(p[c], p[c]) for p in points]
    cuts = [min([lo[0] - LANE_PAD] + [s[0] - 16 for s in every])]
    for i in range(1, len(spec.groups)):
        first, last = hi[i - 1] + 14, lo[i] - 14
        mid = (hi[i - 1] + lo[i]) / 2
        options = [first + k * 2 for k in range(int((last - first) / 2) + 1)] if last > first else [mid]

        spots = [across(b) for b in labels]
        cuts.append(round(max(options, key=functools.partial(_room, mid=mid, runs=flat_runs, labels=spots))))
    cuts.append(max([hi[-1] + LANE_PAD] + [s[1] + 16 for s in every]))
    cuts = [round(x) for x in cuts]
    ext = [along(n.box) for n in lay.nodes] + [along(b) for b in labels] + [(p[a], p[a]) for p in points]
    f0 = min(e[0] for e in ext) - LANE_PAD - lay.head
    f1 = max(e[1] for e in ext) + LANE_PAD
    lay.groups = []
    for i, g in enumerate(spec.groups):
        c0, c1 = cuts[i], cuts[i + 1]
        box = Box(f0, c0, f1 - f0, c1 - c0) if right else Box(c0, f0, c1 - c0, f1 - f0)
        lay.groups.append(GroupBox(g, box, 0))


def _room(y: float, mid: float, runs: list[float], labels: list[tuple[float, float]]) -> tuple[float, float]:
    """How good a place y is for the line between two lanes: clear of flows along it and of labels (up to 30 px
    counts), then near the middle."""
    near = min([abs(y - f) for f in runs] + [0.0 if s0 - 4 <= y <= s1 + 4 else min(abs(y - s0), abs(y - s1))
                                             for s0, s1 in labels] + [999.0])
    return min(near, 30.0), -abs(y - mid)


def _read(spec: Spec, laid: dict[str, Any], lines: dict[str, tuple[list[str], list[str]]], flat: bool,
          chips: bool = False) -> Layout:
    """A Layout from ELK's answer. chips: place the edge labels here (ELK did not)."""
    top = MARGIN + TITLE_PX + 18 + ((SUBTITLE_PX + 8) if spec.subtitle else 0) + 10
    by_node = {n.id: n for n in spec.nodes}
    by_group = {gr.id: gr for gr in spec.groups}
    title_w = text_width(spec.title, TITLE_PX, True) + 2 * MARGIN
    graph_w = float(laid.get("width", 0))
    width = max(graph_w + 2 * MARGIN, title_w, 360)
    dx = (width - graph_w) / 2  # the drawing sits centred under a wider title
    out = Layout(spec=spec, width=width, height=0, top=top)

    def walk(items: list[dict[str, Any]], depth: int) -> None:
        for it in items:
            box = Box(dx + it["x"], top + it["y"], it["width"], it["height"])
            if it["id"] in by_group:
                out.groups.append(GroupBox(by_group[it["id"]], box, depth))
                walk(it.get("children", []), depth + 1)
            else:
                label, tech = lines[it["id"]]
                out.nodes.append(NodeBox(by_node[it["id"]], box, label, tech))

    walk(laid.get("children", []), 0)
    if flat:
        out.groups = _panels(spec, out.nodes)
    taken: list[Box] = [n.box for n in out.nodes]
    solid = [n.box for n in out.nodes] + [g.box for g in out.groups]
    for i, e in enumerate(laid.get("edges", [])):
        pts: list[tuple[float, float]] = []
        for s in e.get("sections", []):
            seq = [s["startPoint"], *s.get("bendPoints", []), s["endPoint"]]
            pts += [(dx + p["x"], top + p["y"]) for p in seq]
        lab = None
        for lb in e.get("labels", []):
            lab = Box(dx + lb["x"], top + lb["y"], lb["width"], lb["height"])
        pts = _centre(_snap(pts), solid)
        edge = spec.edges[i]
        if spec.type == "flow":
            others = [n.box for n in out.nodes if n.node.id not in (edge.from_, edge.to)]
            pts = _straighten(pts, others)
        if (flat or chips) and edge.label:
            ends = {by_node[edge.from_].group, by_node[edge.to].group}
            avoid = taken + [g.box for g in out.groups if not ends & _lineage(spec, g.group.id)]
            lab = _chip(pts, edge.label, avoid, near_start=by_node[edge.from_].form == "decision")
            if lab is not None:
                taken.append(lab)
        out.routes.append(Route(edge, pts, lab))
    _unclash(out)
    styles = {r.edge.style for r in out.routes}
    out.legend = [s for s in ("sync", "async", "data") if s in styles] if spec.legend and len(styles) > 1 else []
    return out


def _fit(lay: Layout) -> None:
    """Size the canvas to what is drawn (ELK's size leaves out a flat layout's panels), moving it all so the drawing
    keeps a margin on every side and sits centred under the title."""
    boxes = [n.box for n in lay.nodes] + [g.box for g in lay.groups] + [r.label for r in lay.routes if r.label]
    xs = [b.x for b in boxes] + [p[0] for r in lay.routes for p in r.points]
    ys = [b.y for b in boxes] + [p[1] for r in lay.routes for p in r.points]
    x1 = max([b.x + b.w for b in boxes] + [p[0] for r in lay.routes for p in r.points])
    y1 = max([b.y + b.h for b in boxes] + [p[1] for r in lay.routes for p in r.points])
    x0, y0 = min(xs), min(ys)
    title_w = text_width(lay.spec.title, TITLE_PX, True) + 2 * MARGIN
    lay.width = max(x1 - x0 + 2 * MARGIN, title_w, 360)
    dx = (lay.width - (x1 - x0)) / 2 - x0
    dy = lay.top - y0

    def mv(b: Box) -> Box:
        return Box(b.x + dx, b.y + dy, b.w, b.h)

    for n in lay.nodes:
        n.box = mv(n.box)
    for g in lay.groups:
        g.box = mv(g.box)
    for r in lay.routes:
        r.points = [(x + dx, y + dy) for x, y in r.points]
        r.label = mv(r.label) if r.label else None
    lay.height = lay.top + (y1 - y0) + MARGIN + (LEGEND_H + 8 if lay.legend else 0)


def _panels(spec: Spec, nodes: list[NodeBox]) -> list[GroupBox]:
    """In a flat layout, each group's panel: around its members, with room for its title."""
    out = []
    for g in spec.groups:
        members = [n.box for n in nodes if n.node.group == g.id]
        if not members:
            continue
        x0 = min(b.x for b in members) - PANEL_PAD
        y0 = min(b.y for b in members) - GROUP_TOP
        x1 = max(b.x + b.w for b in members) + PANEL_PAD
        y1 = max(b.y + b.h for b in members) + PANEL_PAD
        min_w = text_width(g.label, GROUP_PX, True) + 48
        if x1 - x0 < min_w:
            grow = (min_w - (x1 - x0)) / 2
            x0, x1 = x0 - grow, x1 + grow
        out.append(GroupBox(g, Box(x0, y0, x1 - x0, y1 - y0), 0))
    return out


def _lineage(spec: Spec, group: str) -> set[str | None]:
    """A group and every group nested in it."""
    out: set[str | None] = {group}
    grew = True
    while grew:
        more = {g.id for g in spec.groups if g.parent in out} - out
        out |= more
        grew = bool(more)
    return out


def strokes(points: list[tuple[float, float]]) -> list[Box]:
    """A route's straight stretches as thin boxes, for telling whether something sits on the line."""
    return [Box(min(a[0], b[0]) - 1, min(a[1], b[1]) - 1, abs(b[0] - a[0]) + 2, abs(b[1] - a[1]) + 2)
            for a, b in itertools.pairwise(points)]


def _unclash(lay: Layout) -> None:
    """A label that ended up on another flow's line (ELK places labels before LAW centres and straightens the routes)
    moves to the first spot on its own route that is clear of the parts, the other labels and the other lines."""
    for r in lay.routes:
        if r.label is None or not r.edge.label:
            continue
        lines = [b for o in lay.routes if o is not r for b in strokes(o.points)]
        if not any(r.label.overlaps(b) for b in lines):
            continue
        others = [o.label for o in lay.routes if o is not r and o.label is not None]
        avoid = [n.box for n in lay.nodes] + others + lines
        moved = _chip(r.points, r.edge.label, avoid)
        if moved is not None and not any(moved.overlaps(o, pad=4) for o in avoid):
            r.label = moved


def _chip(points: list[tuple[float, float]], label: str, avoid: list[Box], near_start: bool = False) -> Box | None:
    """A label on its route, clear of what it must not cover: the middle of the longest straight stretch if that is
    free, otherwise the first free spot along the stretches, longest first (the middle, if none is free).
    near_start: a decision's Yes / No, as close to the decision as it fits."""
    if len(points) < 2:
        return None
    w = round(text_width(label, EDGE_PX)) + 14
    segs = list(itertools.pairwise(points))
    if not near_start:
        segs.sort(key=lambda s: -(abs(s[1][0] - s[0][0]) + abs(s[1][1] - s[0][1])))
    spots = (0.5, 0.35, 0.65, 0.2, 0.8)
    first: Box | None = None
    for a, b in segs:
        length = abs(b[0] - a[0]) + abs(b[1] - a[1])
        if near_start and length < w + 24 and (a, b) != segs[-1]:
            continue
        for f in (0.25, 0.4, 0.55, 0.7) if near_start else spots:
            cx, cy = a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
            box = Box(cx - w / 2, cy - EDGE_H / 2, w, EDGE_H)
            first = first or box
            if not any(box.overlaps(o, pad=4) for o in avoid):
                return box
    return first


def _straighten(points: list[tuple[float, float]], others: list[Box]) -> list[tuple[float, float]]:
    """A detour made plain: when a route leaves one way and arrives the other (up, then into a side), and the L
    between its two ends is clear of every other shape, take the L."""
    if len(points) < 4:
        return points
    (x0, y0), (x1, y1) = points[0], points[1]
    (xa, ya), (xb, yb) = points[-2], points[-1]
    if x0 == x1 and ya == yb:
        corner = (x0, yb)
    elif y0 == y1 and xa == xb:
        corner = (xb, y0)
    else:
        return points
    legs = [(points[0], corner), (corner, points[-1])]
    clear = all(not _cuts(a, b, o) for a, b in legs for o in others)
    leaving = (corner[1] - y0) * (y1 - y0) > 0 or (corner[0] - x0) * (x1 - x0) > 0  # still leaves the same way
    arriving = (xb - corner[0]) * (xb - xa) > 0 or (yb - corner[1]) * (yb - ya) > 0
    return [points[0], corner, points[-1]] if clear and leaving and arriving else points


def _cuts(a: tuple[float, float], b: tuple[float, float], box: Box) -> bool:
    lo_x, hi_x = sorted((a[0], b[0]))
    lo_y, hi_y = sorted((a[1], b[1]))
    return lo_x < box.x + box.w + 8 and hi_x > box.x - 8 and lo_y < box.y + box.h + 8 and hi_y > box.y - 8


def _centre(points: list[tuple[float, float]], solid: list[Box]) -> list[tuple[float, float]]:
    """Move each inner horizontal stretch of a route (not the ones at its ends, which meet the tiles) to the middle of
    the free band it runs through, so it never hugs a panel's or a component's edge."""
    pts = list(points)
    for i in range(1, len(pts) - 2):
        (x0, y), (x1, y1) = pts[i], pts[i + 1]
        if abs(y - y1) > 0.5:
            continue
        lo, hi = sorted((x0, x1))
        across = [b for b in solid if b.x < hi and b.x + b.w > lo]
        above = max((b.y + b.h for b in across if b.y + b.h <= y + 1), default=None)
        below = min((b.y for b in across if b.y >= y - 1), default=None)
        if above is None or below is None or below - above < 2 * EDGE_H:
            continue
        mid = round((above + below) / 2)
        pts[i], pts[i + 1] = (x0, mid), (x1, mid)
    return pts


def title_box(g: GroupBox, direction: str) -> Box:
    """Where a panel's title is written: centred left to right; at the left top to bottom, where flows come in at
    the middle of the panel's top edge."""
    w = text_width(g.group.label, GROUP_PX, True)
    x = g.box.x + (g.box.w - w) / 2 if direction == "right" else g.box.x + 22
    return Box(x, g.box.y + 16, w, 20)
