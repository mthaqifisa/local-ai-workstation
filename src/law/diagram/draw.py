"""Draw a laid-out architecture diagram as SVG in LAW's house style (ADR-0038): a centred title, soft tier panels,
gradient icon tiles with the component's name and technology under them, right-angled flows with rounded corners
and label chips, and a legend when the flows mean different things."""

from __future__ import annotations

from html import escape

from law.diagram import icons
from law.diagram.layout import (
    EDGE_H,
    EDGE_PX,
    FLOW_LH,
    FLOW_PX,
    FLOW_TECH_LH,
    FLOW_TECH_PX,
    FONT,
    GAP_TILE_TEXT,
    GROUP_PX,
    ICON,
    ITEM_GAP,
    ITEM_H,
    ITEM_PX,
    LABEL_LH,
    LABEL_PX,
    LANE_PX,
    LEGEND_H,
    MARGIN,
    SUBTITLE_PX,
    TECH_LH,
    TECH_PX,
    TILE,
    TITLE_PX,
    Layout,
    NodeBox,
    Route,
    text_width,
    title_box,
    wrap,
)

INK = "#0F172A"
MUTED = "#64748B"
LINE = "#334155"
PANEL = ("#F5F7FA", "#ECEFF4", "#E4E8EE")
PANEL_STROKE = "#DFE4EB"
DASH = {"sync": "", "async": "7 5", "data": "2 5"}
LEGEND = {"sync": "Request / response", "async": "Event / message", "data": "Data flow"}
CORNER = 10
# A flow's shapes: (fill, outline, text). Starts green, ends dark, decisions amber, data indigo, steps white.
FORMS = {"start": ("#ECFDF5", "#10B981", "#064E3B"), "end": ("#1E293B", "#1E293B", "#FFFFFF"),
         "step": ("#FFFFFF", "#94A3B8", INK), "decision": ("#FFFBEB", "#F59E0B", "#78350F"),
         "data": ("#EEF2FF", "#6366F1", "#312E81")}
LANE_LINE = "#CBD5E1"
LANE_HEAD = "#EEF2F7"


def _t(s: str) -> str:
    return escape(s, quote=True)


def _path(points: list[tuple[float, float]]) -> str:
    """An orthogonal polyline with rounded corners."""
    if len(points) < 2:
        return ""
    d = [f"M{points[0][0]:.1f},{points[0][1]:.1f}"]
    for i in range(1, len(points) - 1):
        (x0, y0), (x1, y1), (x2, y2) = points[i - 1], points[i], points[i + 1]
        r = min(CORNER, abs(x1 - x0 + y1 - y0) / 2, abs(x2 - x1 + y2 - y1) / 2)
        ax = x1 - r * ((x1 > x0) - (x1 < x0))
        ay = y1 - r * ((y1 > y0) - (y1 < y0))
        bx = x1 + r * ((x2 > x1) - (x2 < x1))
        by = y1 + r * ((y2 > y1) - (y2 < y1))
        d.append(f"L{ax:.1f},{ay:.1f} Q{x1:.1f},{y1:.1f} {bx:.1f},{by:.1f}")
    d.append(f"L{points[-1][0]:.1f},{points[-1][1]:.1f}")
    return " ".join(d)


def _to_tiles(lay: Layout, r: Route) -> list[tuple[float, float]]:
    """Left to right, ELK ends a flow at the node's side; the arrow should touch the icon tile itself."""
    pts = list(r.points)
    if lay.spec.direction != "right" or len(pts) < 2:
        return pts
    boxes = {n.node.id: n for n in lay.nodes}
    src, dst = boxes[r.edge.from_], boxes[r.edge.to]
    if abs(pts[0][1] - pts[1][1]) < 0.5:
        pts[0] = (src.tile.x + TILE + 3, pts[0][1])
    if abs(pts[-1][1] - pts[-2][1]) < 0.5:
        pts[-1] = (dst.tile.x - 3, pts[-1][1])
    return pts


def _light(hex_colour: str, keep: float = 0.1) -> str:
    """A colour mixed mostly with white: a pale fill in the same hue."""
    rgb = [int(hex_colour[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(255 - (255 - c) * keep):02X}" for c in rgb)


def _flow_node(n: NodeBox) -> str:
    """A flow step: the shape, with its text centred inside."""
    form = n.node.form
    fill, stroke, ink = FORMS[form]
    if n.node.color and form in ("step", "data"):
        stroke = icons.TINTS[n.node.color][1]
        fill = _light(stroke)
    b = n.box
    cx, cy = b.x + b.w / 2, b.y + b.h / 2
    attrs = f'fill="{fill}" stroke="{stroke}" stroke-width="1.6" filter="url(#lift)"'
    if form == "decision":
        shape = (f'<path d="M{cx:.1f},{b.y:.1f} L{b.x + b.w:.1f},{cy:.1f} L{cx:.1f},{b.y + b.h:.1f} '
                 f'L{b.x:.1f},{cy:.1f} Z" stroke-linejoin="round" {attrs}/>')
        room = b.w * (1 - n.text_h / b.h)  # the diamond's width at the top of the text
    elif form == "data":
        k = 10
        shape = (f'<path d="M{b.x + k:.1f},{b.y:.1f} L{b.x + b.w:.1f},{b.y:.1f} L{b.x + b.w - k:.1f},{b.y + b.h:.1f} '
                 f'L{b.x:.1f},{b.y + b.h:.1f} Z" stroke-linejoin="round" {attrs}/>')
        room = b.w - 2 * k - 8
    else:
        r = b.h / 2 if form in ("start", "end") else 10
        shape = f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.1f}" height="{b.h:.1f}" rx="{r:.1f}" {attrs}/>'
        room = b.w - (b.h if form in ("start", "end") else 16)
    out = [f'<g class="node" data-id="{_t(n.node.id)}">', shape]
    y = cy - n.text_h / 2
    for line in n.label:
        y += FLOW_LH
        out.append(f'<text x="{cx:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="{FLOW_PX}" '
                   f'font-weight="700" fill="{ink}" data-fit="{room:.0f}">{_t(line)}</text>')
    for line in n.tech:
        y += FLOW_TECH_LH
        tech_ink = ink if form == "end" else MUTED
        out.append(f'<text x="{cx:.1f}" y="{y - 3:.1f}" text-anchor="middle" font-size="{FLOW_TECH_PX}" '
                   f'fill="{tech_ink}" data-fit="{room:.0f}">{_t(line)}</text>')
    out.append("</g>")
    return "".join(out)


def _lanes(lay: Layout) -> list[str]:
    """Swimlanes: bands edge to edge, a header with the lane's name (a column at the left, or a row at the top),
    framed together."""
    right = lay.spec.direction == "right"
    out = []
    for i, g in enumerate(lay.groups):
        b = g.box
        body = "#FFFFFF" if i % 2 == 0 else "#F8FAFC"
        out.append(f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.1f}" height="{b.h:.1f}" fill="{body}" '
                   f'stroke="{LANE_LINE}"/>')
        hw, hh = (lay.head, b.h) if right else (b.w, lay.head)
        out.append(f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{hw:.1f}" height="{hh:.1f}" fill="{LANE_HEAD}" '
                   f'stroke="{LANE_LINE}"/>')
        lines = wrap(g.group.label, LANE_PX, hw - 24, bold=True, max_lines=3)
        y = b.y + hh / 2 - len(lines) * 18 / 2
        for line in lines:
            y += 18
            out.append(f'<text x="{b.x + hw / 2:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="{LANE_PX}" '
                       f'font-weight="700" fill="#1E293B" data-fit="{hw - 12:.0f}">{_t(line)}</text>')
    x0 = min(g.box.x for g in lay.groups)
    y0 = min(g.box.y for g in lay.groups)
    x1 = max(g.box.x + g.box.w for g in lay.groups)
    y1 = max(g.box.y + g.box.h for g in lay.groups)
    out.append(f'<rect x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}" fill="none" '
               f'stroke="#94A3B8" stroke-width="1.3" filter="url(#panel)"/>')
    return out


def _node(n: NodeBox) -> str:
    (top, bottom), name = icons.tile(n.node.kind, n.node.color, n.node.icon, n.node.tech, n.node.label)
    body, filled = icons.icon(name)
    t = n.tile
    grad = f"g-{top[1:]}-{bottom[1:]}"
    cx = n.box.x + n.box.w / 2
    out = [f'<g class="node" data-id="{_t(n.node.id)}">',
           f'<rect x="{t.x:.1f}" y="{t.y:.1f}" width="{TILE}" height="{TILE}" rx="17" fill="url(#{grad})" '
           f'filter="url(#lift)"/>']
    if filled:
        size = ICON * 0.92
        at = f"translate({cx - size / 2:.1f},{t.y + (TILE - size) / 2:.1f}) scale({size / 24:.4f})"
        out.append(f'<g transform="{at}" fill="#FFFFFF">{body}</g>')
    else:
        at = f"translate({cx - ICON / 2:.1f},{t.y + (TILE - ICON) / 2:.1f}) scale({ICON / 24:.4f})"
        out.append(f'<g transform="{at}" fill="none" stroke="#FFFFFF" stroke-width="1.6" stroke-linecap="round" '
                   f'stroke-linejoin="round">{body}</g>')
    y = t.y + TILE + GAP_TILE_TEXT
    for line in n.label:
        y += LABEL_LH
        out.append(f'<text x="{cx:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="{LABEL_PX}" font-weight="700" '
                   f'fill="{INK}" data-fit="{n.box.w:.0f}">{_t(line)}</text>')
    for line in n.tech:
        y += TECH_LH
        out.append(f'<text x="{cx:.1f}" y="{y - 3:.1f}" text-anchor="middle" font-size="{TECH_PX}" fill="{MUTED}" '
                   f'data-fit="{n.box.w:.0f}">{_t(line)}</text>')
    if n.node.items:
        y += 6
        for item in n.node.items:
            w = text_width(item, ITEM_PX) + 20
            out.append(f'<rect x="{cx - w / 2:.1f}" y="{y:.1f}" width="{w:.1f}" height="{ITEM_H}" rx="9" '
                       f'fill="#FFFFFF" stroke="{bottom}" stroke-opacity="0.55"/>'
                       f'<text x="{cx:.1f}" y="{y + ITEM_H / 2 + ITEM_PX * 0.36:.1f}" text-anchor="middle" '
                       f'font-size="{ITEM_PX}" fill="{INK}" data-fit="{w:.0f}">{_t(item)}</text>')
            y += ITEM_H + ITEM_GAP
    out.append("</g>")
    return "".join(out)


def svg(lay: Layout) -> str:
    spec = lay.spec
    flow = spec.type == "flow"
    grads = set() if flow else {icons.tile(n.node.kind, n.node.color, n.node.icon)[0] for n in lay.nodes}
    defs = ['<filter id="lift" x="-20%" y="-20%" width="140%" height="150%"><feDropShadow dx="0" dy="3" '
            'stdDeviation="3.5" flood-color="#0F172A" flood-opacity="0.18"/></filter>',
            '<filter id="panel" x="-5%" y="-5%" width="110%" height="115%"><feDropShadow dx="0" dy="1.5" '
            'stdDeviation="2.5" flood-color="#0F172A" flood-opacity="0.07"/></filter>',
            f'<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
            f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{LINE}"/></marker>']
    for top, bottom in sorted(grads):
        defs.append(f'<linearGradient id="g-{top[1:]}-{bottom[1:]}" x1="0" y1="0" x2="0" y2="1">'
                    f'<stop offset="0" stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/></linearGradient>')
    w, h = lay.width, lay.height
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w:.0f}" height="{h:.0f}" viewBox="0 0 {w:.0f} {h:.0f}" '
           f'font-family="{FONT}" role="img" aria-label="{_t(spec.title)}">',
           f"<title>{_t(spec.title)}</title><defs>{''.join(defs)}</defs>",
           f'<rect width="{w:.0f}" height="{h:.0f}" fill="#FFFFFF"/>',
           f'<text x="{w / 2:.1f}" y="{MARGIN + TITLE_PX:.1f}" text-anchor="middle" font-size="{TITLE_PX}" '
           f'font-weight="800" fill="{INK}" data-fit="{w - 2 * MARGIN:.0f}">{_t(spec.title)}</text>']
    if spec.subtitle:
        out.append(f'<text x="{w / 2:.1f}" y="{MARGIN + TITLE_PX + 12 + SUBTITLE_PX:.1f}" text-anchor="middle" '
                   f'font-size="{SUBTITLE_PX}" fill="{MUTED}" data-fit="{w - 2 * MARGIN:.0f}">'
                   f'{_t(spec.subtitle)}</text>')
    if lay.head:
        out += _lanes(lay)
    for g in [] if lay.head else sorted(lay.groups, key=lambda g: g.depth):
        b = g.box
        tb = title_box(g, spec.direction)
        out.append(f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.1f}" height="{b.h:.1f}" rx="16" '
                   f'fill="{PANEL[min(g.depth, 2)]}" stroke="{PANEL_STROKE}" filter="url(#panel)"/>'
                   f'<text x="{tb.x:.1f}" y="{b.y + 31:.1f}" font-size="{GROUP_PX}" '
                   f'font-weight="700" fill="#1E293B" data-fit="{b.w - 16:.0f}">{_t(g.group.label)}</text>')
    for r in lay.routes:
        dash = f' stroke-dasharray="{DASH[r.edge.style]}"' if DASH[r.edge.style] else ""
        start = ' marker-start="url(#arrow)"' if r.edge.both else ""
        pts = r.points if flow else _to_tiles(lay, r)
        out.append(f'<path d="{_path(pts)}" fill="none" stroke="{LINE}" stroke-width="1.7" '
                   f'stroke-linecap="round" stroke-linejoin="round"{dash}{start} marker-end="url(#arrow)"/>')
    for r in lay.routes:
        if r.label is None or not r.edge.label:
            continue
        b = r.label
        out.append(f'<rect x="{b.x:.1f}" y="{b.y:.1f}" width="{b.w:.1f}" height="{EDGE_H}" rx="6" fill="#FFFFFF" '
                   f'stroke="#E2E8F0"/><text x="{b.x + b.w / 2:.1f}" y="{b.y + EDGE_H / 2 + EDGE_PX * 0.36:.1f}" '
                   f'text-anchor="middle" font-size="{EDGE_PX}" fill="#1E293B" data-fit="{b.w:.0f}">'
                   f'{_t(r.edge.label)}</text>')
    out.extend(_flow_node(n) if flow else _node(n) for n in lay.nodes)
    if lay.legend:
        x: float = MARGIN
        y = h - MARGIN - LEGEND_H / 2 + 6
        for style in lay.legend:
            dash = f' stroke-dasharray="{DASH[style]}"' if DASH[style] else ""
            out.append(f'<path d="M{x:.1f},{y:.1f} h34" stroke="{LINE}" stroke-width="1.7" stroke-linecap="round"'
                       f'{dash} marker-end="url(#arrow)"/><text x="{x + 44:.1f}" y="{y + 4:.1f}" font-size="12" '
                       f'fill="{MUTED}">{LEGEND[style]}</text>')
            x += 44 + text_width(LEGEND[style], 12) + 28
    out.append("</svg>")
    return "".join(out)

