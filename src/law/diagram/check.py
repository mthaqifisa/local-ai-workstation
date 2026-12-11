"""Deterministic checks on a laid-out architecture diagram (ADR-0038). A problem is a sentence the agent can act on;
an empty list is a pass. The independent judge (law.diagram.judge) scores what the checks cannot: whether it reads."""

from __future__ import annotations

import itertools

from law.diagram.layout import Box, Layout, NodeBox, Route, strokes, title_box

MAX_W, MAX_H = 3600, 2600  # past this, the text is unreadable on a page or a screen
MAX_ASPECT = 4.0


def _crosses(a: tuple[float, float], b: tuple[float, float], box: Box) -> bool:
    """Whether the axis-aligned segment a-b passes through the inside of box (touching its edge is fine)."""
    inner = Box(box.x + 3, box.y + 3, box.w - 6, box.h - 6)
    lo_x, hi_x = sorted((a[0], b[0]))
    lo_y, hi_y = sorted((a[1], b[1]))
    return lo_x < inner.x + inner.w and hi_x > inner.x and lo_y < inner.y + inner.h and hi_y > inner.y


def problems(lay: Layout) -> list[str]:
    out: list[str] = []
    nodes = lay.nodes
    for i, a in enumerate(nodes):
        for b in nodes[i + 1:]:
            if a.box.overlaps(b.box, pad=8):
                out.append(f"{a.node.id} and {b.node.id} overlap")
    groups = {g.group.id: g for g in lay.groups}
    for n in nodes:
        for g in lay.groups:
            inside = g.box.contains(n.box)
            member = _member(lay, n.node.group, g.group.id)
            if member and not inside:
                out.append(f"{n.node.id} sticks out of its group {g.group.id}")
            if not member and g.box.overlaps(n.box):
                out.append(f"{n.node.id} lies over group {g.group.id}, which it is not in")
    for g in lay.groups:
        parent = groups.get(g.group.parent) if g.group.parent else None
        if parent is not None and not parent.box.contains(g.box):
            out.append(f"group {g.group.id} sticks out of {parent.group.id}")
    for i, g in enumerate(lay.groups):
        for h in lay.groups[i + 1:]:
            related = _member(lay, g.group.id, h.group.id) or _member(lay, h.group.id, g.group.id)
            if not related and g.box.overlaps(h.box):
                out.append(f"groups {g.group.id} and {h.group.id} overlap")
    by_id = {n.node.id: n for n in nodes}
    for r in lay.routes:
        name = f"{r.edge.from_} -> {r.edge.to}"
        if len(r.points) < 2:
            out.append(f"flow {name} has no route")
            continue
        ends = {r.edge.from_, r.edge.to}
        for p, q in itertools.pairwise(r.points):
            if abs(p[0] - q[0]) > 0.5 and abs(p[1] - q[1]) > 0.5:
                out.append(f"flow {name} has a slanted segment")
                break
        hit = next((n.node.id for n in nodes if n.node.id not in ends
                    and any(_crosses(a, b, n.box) for a, b in itertools.pairwise(r.points))), None)
        if hit:
            out.append(f"flow {name} runs through {hit}")
        for g in lay.groups:
            if _along(r.points, g.box, across=lay.head > 0 and lay.spec.direction == "down"):
                out.append(f"flow {name} runs along the edge of group {g.group.id}")
        if not lay.head:  # swimlanes: flows go from lane to lane, and lane names sit in their headers
            out += _over_groups(lay, r, by_id, name, ends)
        if r.label is not None:
            over = next((n.node.id for n in nodes if r.label.overlaps(n.box)), None)
            if over:
                out.append(f"the label of {name} covers {over}")
            crossed = next((o for o in lay.routes if o is not r and r.edge.label
                            and any(r.label.overlaps(b) for b in strokes(o.points))), None)
            if crossed is not None:
                out.append(f"the label of {name} covers the flow {crossed.edge.from_} -> {crossed.edge.to}")
        for end in ends:
            if end not in by_id:
                out.append(f"flow {name} ends at a missing node")
    labels = [(r, r.label) for r in lay.routes if r.label is not None and r.edge.label]
    for i, (r, la) in enumerate(labels):
        for s, lb in labels[i + 1:]:
            if la.overlaps(lb, pad=2):
                out.append(f"the labels of {r.edge.from_} -> {r.edge.to} and {s.edge.from_} -> {s.edge.to} overlap")
    if lay.width > MAX_W or lay.height > MAX_H:
        out.append(f"the diagram is {lay.width:.0f}x{lay.height:.0f} px, too big to read: split it into views "
                   f"(e.g. context and container) or group the parts")
    ratio = max(lay.width / lay.height, lay.height / lay.width)
    if ratio > MAX_ASPECT:
        other = "down" if lay.spec.direction == "right" else "right"
        out.append(f"the diagram is {ratio:.1f} times longer than it is wide: try direction: {other}, or groups")
    return out


def _along(points: list[tuple[float, float]], pb: Box, across: bool) -> bool:
    """Whether a flow runs along a panel's top or bottom edge (or, across: its left or right edge) for 40 px or more,
    where it reads as part of the panel's outline."""
    for p, q in itertools.pairwise(points):
        if across:
            p, q, pb = (p[1], p[0]), (q[1], q[0]), Box(pb.y, pb.x, pb.h, pb.w)
        if (abs(p[1] - q[1]) < 0.5 and min(abs(p[1] - pb.y), abs(p[1] - pb.y - pb.h)) < 10
                and min(max(p[0], q[0]), pb.x + pb.w) - max(min(p[0], q[0]), pb.x) > 40):
            return True
    return False


def _over_groups(lay: Layout, r: Route, by_id: dict[str, NodeBox], name: str, ends: set[str]) -> list[str]:
    """A flow crossing a panel's title, or running over a panel neither of its ends is in."""
    out = []
    for g in lay.groups:
        tb = title_box(g, lay.spec.direction)
        if any(_crosses(p, q, tb) for p, q in itertools.pairwise(r.points)):
            out.append(f"flow {name} crosses the title of group {g.group.id}")
    homes = {g.group.id for end in ends for g in lay.groups if _member(lay, by_id[end].node.group, g.group.id)}
    for g in lay.groups:
        if g.group.id in homes:
            continue
        if any(_crosses(a, b, g.box) for a, b in itertools.pairwise(r.points)):
            out.append(f"flow {name} runs over group {g.group.id}, which neither end is in")
        elif r.label is not None and r.label.overlaps(g.box):
            out.append(f"the label of {name} sits on group {g.group.id}")
    return out


def _member(lay: Layout, group: str | None, ancestor: str) -> bool:
    """Whether group is ancestor or nested inside it."""
    parents = {g.group.id: g.group.parent for g in lay.groups}
    while group is not None:
        if group == ancestor:
            return True
        group = parents.get(group)
    return False
