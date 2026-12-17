"""ER diagrams (type: erd) in LAW's house style (ADR-0038).

Each table is a card: its name on a tinted header, then one row a column with a key badge (PK, FK, UK), the column's
name and its type. ELK places the cards and routes the relationships at right angles between them; each end of a
relationship carries crow's-foot notation (a bar for one, a fork for many) and the relationship's verb sits on a chip
at its middle. Cards are sized from their text, so nothing is placed by hand.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import escape
from typing import Any

from law.diagram.layout import EDGE_H, EDGE_PX, FONT, MARGIN, SUBTITLE_PX, TITLE_PX, run_elk, text_width
from law.diagram.spec import Column, Edge, Node, Spec

INK = "#0F172A"
MUTED = "#64748B"
LINE = "#334155"
HEAD_FILL = ("#3B82F6", "#1D4ED8")
ROW_ALT = "#F8FAFC"
CARD_STROKE = "#CBD5E1"
MONO = "'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"
BADGE = {"PK": ("#FEF3C7", "#92400E"), "FK": ("#E0E7FF", "#3730A3"), "UK": ("#DCFCE7", "#166534")}

HEAD_H, ROW_H = 36, 26
HEAD_PX, NAME_PX, TYPE_PX, BADGE_PX = 14.0, 12.5, 11.5, 9.5
PAD = 12
BADGE_W = 34  # a key badge's slot, kept on every row so names line up
BADGE_W2 = 62  # the slot when a table has a column that is both PK and FK (two badges)
CHIP_W = 26
NAME_TYPE_GAP = 18
MIN_W = 200
FOOT = 12  # how far a crow's foot reaches along its line
FOOT_SPREAD = 8  # half the width of a fork's mouth
STEM = 26  # straight line out of a card before any bend, so its ends have room for the notation
MAX_WIDTH = 2600


def _t(s: str) -> str:
    return escape(s, quote=True)


def mono_width(text: str, px: float) -> float:
    return len(text) * px * 0.62


@dataclass
class Table:
    node: Node
    x: float
    y: float
    w: float
    h: float


@dataclass
class Link:
    edge: Edge
    points: list[tuple[float, float]]
    label_at: tuple[float, float] | None


@dataclass
class Drawn:
    svg: str
    width: float
    height: float
    problems: list[str] = field(default_factory=list)


def slot(n: Node) -> float:
    return BADGE_W2 if any(c.key == "PK FK" for c in n.columns) else BADGE_W


def _row_w(c: Column, badges: float) -> float:
    return badges + text_width(c.name, NAME_PX, c.key is not None) + NAME_TYPE_GAP + mono_width(c.type, TYPE_PX)


def card_size(n: Node) -> tuple[float, float]:
    w = max(MIN_W, text_width(n.label, HEAD_PX, True) + 2 * PAD, *(_row_w(c, slot(n)) + 2 * PAD for c in n.columns))
    return round(w), HEAD_H + ROW_H * len(n.columns)


def graph(spec: Spec) -> dict[str, Any]:
    children = []
    for n in spec.nodes:
        w, h = card_size(n)
        children.append({"id": n.id, "width": w, "height": h})
    edges = []
    for i, e in enumerate(spec.edges):
        edge: dict[str, Any] = {"id": f"e{i}", "sources": [e.from_], "targets": [e.to]}
        if e.label:
            edge["labels"] = [{"id": f"e{i}.l", "text": e.label, "width": round(text_width(e.label, EDGE_PX)) + 14,
                               "height": EDGE_H}]
        edges.append(edge)
    return {"id": "root", "children": children, "edges": edges, "layoutOptions": {
        "elk.algorithm": "layered", "elk.direction": "DOWN" if spec.direction == "down" else "RIGHT",
        "elk.edgeRouting": "ORTHOGONAL", "elk.spacing.nodeNode": "56",
        "elk.layered.spacing.nodeNodeBetweenLayers": "110", "elk.spacing.edgeNode": "30",
        "elk.spacing.edgeEdge": "18", "elk.layered.spacing.edgeNodeBetweenLayers": str(STEM),
        "elk.edgeLabels.placement": "CENTER", "elk.spacing.edgeLabel": "4",
        "elk.layered.nodePlacement.strategy": "NETWORK_SIMPLEX",
        "elk.layered.considerModelOrder.strategy": "NODES_AND_EDGES", "elk.spacing.componentComponent": "80",
        "org.eclipse.elk.json.shapeCoords": "ROOT", "org.eclipse.elk.json.edgeCoords": "ROOT",
        "elk.padding": "[top=0,left=0,bottom=0,right=0]"}}


def _read(spec: Spec, laid: dict[str, Any]) -> tuple[list[Table], list[Link]]:
    by_id = {n.id: n for n in spec.nodes}
    tables = [Table(by_id[c["id"]], float(c["x"]), float(c["y"]), float(c["width"]), float(c["height"]))
              for c in laid.get("children", [])]
    links = []
    for i, e in enumerate(laid.get("edges", [])):
        pts: list[tuple[float, float]] = []
        for s in e.get("sections", []):
            seq = [s["startPoint"], *s.get("bendPoints", []), s["endPoint"]]
            pts += [(float(p["x"]), float(p["y"])) for p in seq]
        label_at = None
        if e.get("labels"):
            lb = e["labels"][0]
            label_at = (float(lb["x"]) + float(lb["width"]) / 2, float(lb["y"]) + float(lb["height"]) / 2)
        links.append(Link(spec.edges[i], pts, label_at))
    return tables, links


def _unit(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """The unit vector from a to b (lines are orthogonal, so it is along one axis)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dx) >= abs(dy):
        return (1.0 if dx >= 0 else -1.0), 0.0
    return 0.0, (1.0 if dy >= 0 else -1.0)


def notation(end: tuple[float, float], inward: tuple[float, float], many: bool) -> str:
    """Crow's foot at a table's edge: `end` is on the card, `inward` points from the line into the card. One: two
    bars across the line; many: a fork that opens onto the card, and a bar (one or many)."""
    ux, uy = inward
    px, py = -uy, ux  # across the line
    out = []

    def at(back: float, side: float) -> tuple[float, float]:
        return end[0] - ux * back + px * side, end[1] - uy * back + py * side

    def bar(back: float) -> str:
        (x1, y1), (x2, y2) = at(back, -FOOT_SPREAD), at(back, FOOT_SPREAD)
        return f'<path d="M{x1:.1f},{y1:.1f} L{x2:.1f},{y2:.1f}" stroke="{LINE}" stroke-width="1.7"/>'

    if many:
        (tx, ty) = at(FOOT, 0)
        for side in (-FOOT_SPREAD, 0.0, FOOT_SPREAD):
            fx, fy = at(0, side)
            out.append(f'<path d="M{tx:.1f},{ty:.1f} L{fx:.1f},{fy:.1f}" stroke="{LINE}" stroke-width="1.7"/>')
        out.append(bar(FOOT + 5))
    else:
        out += [bar(7), bar(13)]
    return "".join(out)


def _path(points: list[tuple[float, float]]) -> str:
    return "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in points)


def _card(t: Table) -> str:
    n = t.node
    out = [f'<g filter="url(#lift)"><rect x="{t.x:.1f}" y="{t.y:.1f}" width="{t.w:.1f}" height="{t.h:.1f}" rx="10" '
           f'fill="#FFFFFF" stroke="{CARD_STROKE}"/></g>',
           f'<path d="M{t.x:.1f},{t.y + HEAD_H:.1f} V{t.y + 10:.1f} Q{t.x:.1f},{t.y:.1f} {t.x + 10:.1f},{t.y:.1f} '
           f'H{t.x + t.w - 10:.1f} Q{t.x + t.w:.1f},{t.y:.1f} {t.x + t.w:.1f},{t.y + 10:.1f} V{t.y + HEAD_H:.1f} Z" '
           f'fill="url(#erd-head)"/>',
           f'<text x="{t.x + PAD:.1f}" y="{t.y + HEAD_H / 2 + HEAD_PX * 0.36:.1f}" font-size="{HEAD_PX}" '
           f'font-weight="700" fill="#FFFFFF" data-fit="{t.w - 2 * PAD:.0f}">{_t(n.label)}</text>']
    for i, c in enumerate(n.columns):
        y = t.y + HEAD_H + i * ROW_H
        last = i == len(n.columns) - 1
        if i % 2 == 1 and not last:
            out.append(f'<rect x="{t.x + 1:.1f}" y="{y:.1f}" width="{t.w - 2:.1f}" height="{ROW_H}" fill="{ROW_ALT}"/>')
        elif i % 2 == 1:  # the last row keeps the card's rounded corners
            out.append(f'<path d="M{t.x + 1:.1f},{y:.1f} H{t.x + t.w - 1:.1f} V{y + ROW_H - 10:.1f} '
                       f'Q{t.x + t.w - 1:.1f},{y + ROW_H - 1:.1f} {t.x + t.w - 10:.1f},{y + ROW_H - 1:.1f} '
                       f'H{t.x + 10:.1f} Q{t.x + 1:.1f},{y + ROW_H - 1:.1f} {t.x + 1:.1f},{y + ROW_H - 10:.1f} Z" '
                       f'fill="{ROW_ALT}"/>')
        if i:
            out.append(f'<path d="M{t.x + 1:.1f},{y:.1f} H{t.x + t.w - 1:.1f}" stroke="#EEF2F6"/>')
        mid = y + ROW_H / 2
        for k, key in enumerate(c.key.split() if c.key else []):
            out.append(_chip(t.x + PAD - 2 + k * (CHIP_W + 2), mid, key))
        badges = slot(n)
        weight = ' font-weight="700"' if c.key else ""
        out.append(f'<text x="{t.x + PAD + badges:.1f}" y="{mid + NAME_PX * 0.36:.1f}" font-size="{NAME_PX}"{weight} '
                   f'fill="{INK}" data-fit="{t.w - 2 * PAD - badges:.0f}">{_t(c.name)}</text>')
        if c.type:
            out.append(f'<text x="{t.x + t.w - PAD:.1f}" y="{mid + TYPE_PX * 0.36:.1f}" text-anchor="end" '
                       f'font-family="{MONO}" font-size="{TYPE_PX}" fill="{MUTED}">{_t(c.type)}</text>')
    return "".join(out)


def _chip(x: float, mid: float, key: str) -> str:
    fill, ink = BADGE[key]
    return (f'<rect x="{x:.1f}" y="{mid - 8:.1f}" width="{CHIP_W}" height="16" rx="4" fill="{fill}"/>'
            f'<text x="{x + CHIP_W / 2:.1f}" y="{mid + BADGE_PX * 0.36:.1f}" text-anchor="middle" '
            f'font-size="{BADGE_PX}" font-weight="700" fill="{ink}">{key}</text>')


def _legend(x: float, y: float) -> str:
    """Bar = one, fork = many, and what each key badge means."""
    out = []
    for many, words in ((False, "one"), (True, "many")):
        out.append(f'<path d="M{x:.1f},{y:.1f} h30" stroke="{LINE}" stroke-width="1.7"/>')
        out.append(notation((x + 30, y), (1.0, 0.0), many))
        out.append(f'<text x="{x + 40:.1f}" y="{y + 4:.1f}" font-size="12" fill="{MUTED}">{words}</text>')
        x += 40 + text_width(words, 12) + 26
    for key, words in (("PK", "primary key"), ("FK", "foreign key"), ("UK", "unique")):
        out.append(_chip(x, y, key))
        out.append(f'<text x="{x + CHIP_W + 6:.1f}" y="{y + 4:.1f}" font-size="12" fill="{MUTED}">{words}</text>')
        x += CHIP_W + 6 + text_width(words, 12) + 22
    return "".join(out)


def _problems(tables: list[Table], links: list[Link], width: float) -> list[str]:
    out = []
    for i, a in enumerate(tables):
        for b in tables[i + 1:]:
            if a.x < b.x + b.w and b.x < a.x + a.w and a.y < b.y + b.h and b.y < a.y + a.h:
                out.append(f"tables {a.node.id} and {b.node.id} overlap")
    for link in links:
        if len(link.points) < 2:
            out.append(f"relationship {link.edge.from_} -> {link.edge.to} has no line")
    if width > MAX_WIDTH:
        out.append(f"the diagram is {width:.0f} px wide; split the schema into domains (one ER diagram each)")
    return out


def render(spec: Spec) -> Drawn:
    laid = run_elk(graph(spec))
    tables, links = _read(spec, laid)
    top = MARGIN + TITLE_PX + 24 + (SUBTITLE_PX + 12 if spec.subtitle else 0)
    xs = [t.x for t in tables] + [p[0] for link in links for p in link.points]
    x2 = [t.x + t.w for t in tables] + [p[0] for link in links for p in link.points]
    ys = [t.y for t in tables] + [p[1] for link in links for p in link.points]
    y2 = [t.y + t.h for t in tables] + [p[1] for link in links for p in link.points]
    dx, dy = MARGIN - min(xs), top - min(ys)
    for t in tables:
        t.x, t.y = t.x + dx, t.y + dy
    for link in links:
        link.points = [(x + dx, y + dy) for x, y in link.points]
        if link.label_at:
            link.label_at = (link.label_at[0] + dx, link.label_at[1] + dy)
    title_w = max(text_width(spec.title, TITLE_PX, True), text_width(spec.subtitle, SUBTITLE_PX)) + 2 * MARGIN
    w = max(max(x2) - min(xs) + 2 * MARGIN, title_w)
    legend_y = max(y2) - min(ys) + top + 30
    h = legend_y + MARGIN
    if w > max(x2) - min(xs) + 2 * MARGIN:  # a title wider than the drawing: centre the drawing under it
        shift = (w - (max(x2) - min(xs) + 2 * MARGIN)) / 2
        for t in tables:
            t.x += shift
        for link in links:
            link.points = [(x + shift, y) for x, y in link.points]
            if link.label_at:
                link.label_at = (link.label_at[0] + shift, link.label_at[1])
    a, b = HEAD_FILL
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:.0f}" height="{h:.0f}" viewBox="0 0 {w:.0f} {h:.0f}" '
           f'font-family="{FONT}" role="img" aria-label="{_t(spec.title)}">',
           f"<title>{_t(spec.title)}</title><defs>"
           '<filter id="lift" x="-10%" y="-10%" width="120%" height="125%"><feDropShadow dx="0" dy="3" '
           'stdDeviation="3.5" flood-color="#0F172A" flood-opacity="0.14"/></filter>'
           f'<linearGradient id="erd-head" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{a}"/>'
           f'<stop offset="1" stop-color="{b}"/></linearGradient></defs>',
           f'<rect width="{w:.0f}" height="{h:.0f}" fill="#FFFFFF"/>',
           f'<text x="{w / 2:.1f}" y="{MARGIN + TITLE_PX:.1f}" text-anchor="middle" font-size="{TITLE_PX}" '
           f'font-weight="800" fill="{INK}" data-fit="{w - 2 * MARGIN:.0f}">{_t(spec.title)}</text>']
    if spec.subtitle:
        out.append(f'<text x="{w / 2:.1f}" y="{MARGIN + TITLE_PX + 12 + SUBTITLE_PX:.1f}" text-anchor="middle" '
                   f'font-size="{SUBTITLE_PX}" fill="{MUTED}" data-fit="{w - 2 * MARGIN:.0f}">'
                   f'{_t(spec.subtitle)}</text>')
    for link in links:
        if len(link.points) < 2:
            continue
        pts = link.points
        out.append(f'<path d="{_path(pts)}" fill="none" stroke="{LINE}" stroke-width="1.7" stroke-linejoin="round"/>')
        left, right = (link.edge.card or "1:N").split(":")
        out.append(notation(pts[0], _unit(pts[1], pts[0]), left == "N"))
        out.append(notation(pts[-1], _unit(pts[-2], pts[-1]), right == "N"))
    for link in links:
        if link.label_at and link.edge.label:
            cx, cy = link.label_at
            lw = text_width(link.edge.label, EDGE_PX) + 14
            out.append(f'<rect x="{cx - lw / 2:.1f}" y="{cy - EDGE_H / 2:.1f}" width="{lw:.1f}" height="{EDGE_H}" '
                       f'rx="6" fill="#FFFFFF" stroke="#E2E8F0"/><text x="{cx:.1f}" y="{cy + EDGE_PX * 0.36:.1f}" '
                       f'text-anchor="middle" font-size="{EDGE_PX}" font-style="italic" fill="#1E293B" '
                       f'data-fit="{lw:.0f}">{_t(link.edge.label)}</text>')
    out.extend(_card(t) for t in tables)
    out.append(_legend(MARGIN, legend_y))
    out.append("</svg>")
    return Drawn("".join(out), w, h, _problems(tables, links, w))
