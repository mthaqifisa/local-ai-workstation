"""Sequence diagrams (type: sequence) in LAW's house style (ADR-0038).

Participants stand across the top as the same icon tiles as an architecture diagram, with dashed lifelines down the
page; each message is a numbered arrow with its operation above it and, under it, a card with the payload it carries.
alt, opt, loop and par blocks are titled frames. The layout is built here, row by row: columns are spaced so every
label and payload card fits between the two lifelines it joins, and nothing else needs a layout engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html import escape

from law.diagram import icons
from law.diagram.layout import (
    FONT,
    LABEL_LH,
    LABEL_PX,
    LEGEND_H,
    MARGIN,
    SUBTITLE_PX,
    TECH_LH,
    TECH_PX,
    TITLE_PX,
    text_width,
    wrap,
)
from law.diagram.spec import Block, Message, Node, Note, Spec, Step

INK = "#0F172A"
MUTED = "#64748B"
LINE = "#334155"
LIFELINE = "#CBD5E1"
MONO = "'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"

HEAD_TILE, HEAD_ICON = 56, 28
HEAD_TEXT_W = 150
COL_GAP = 40  # between two participants' name blocks
MSG_PX = 13.0
BADGE = 20  # a message number's circle
SPAN_PAD = 22  # between a label or payload card and the lifelines either side
PAY_PX, PAY_LH, PAY_PAD = 11.5, 16, 8
ROW_GAP = 20
SELF_W, SELF_H = 34, 26
NOTE_PX, NOTE_LH, NOTE_W = 12.0, 16, 420
FRAME_PAD, TAB_H = 16, 22
MAX_WIDTH = 1700  # wider than this shrinks past reading on a page: fewer participants or shorter labels
# A payload card's accent: what kind of message it rides on.
ACCENT = {"sync": "#3B82F6", "async": "#A855F7", "reply": "#10B981"}
LEGEND = {"sync": "Call (waits for the reply)", "async": "Async message / event", "reply": "Response"}
FRAME_TINT = {"alt": "#F59E0B", "opt": "#0EA5E9", "loop": "#8B5CF6", "par": "#10B981"}


def _t(s: str) -> str:
    return escape(s, quote=True)


def mono_width(text: str, px: float) -> float:
    return len(text) * px * 0.62  # SF Mono, Menlo and Consolas advance 0.6 em; a little room for the browser


@dataclass
class Head:
    id: str
    cx: float
    w: float
    label: list[str]
    tech: list[str]


@dataclass
class Canvas:
    """What has been drawn so far, in layout coordinates, and how far it reaches left and right."""

    under: list[str] = field(default_factory=list)  # frames: drawn first
    over: list[str] = field(default_factory=list)  # arrows, labels, cards, notes
    xmin: float = 0.0
    xmax: float = 0.0
    styles: set[str] = field(default_factory=set)
    count: int = 0

    def reach(self, x0: float, x1: float) -> None:
        self.xmin = min(self.xmin, x0)
        self.xmax = max(self.xmax, x1)


def _label_w(m: Message, numbered: bool) -> float:
    return text_width(m.label, MSG_PX, bold=True) + (BADGE + 6 if numbered else 0)


def _card_w(m: Message) -> float:
    return max((mono_width(p, PAY_PX) for p in m.payload), default=0) + 2 * 12 if m.payload else 0


def _card_h(m: Message) -> float:
    return len(m.payload) * PAY_LH + 2 * PAY_PAD - 4 if m.payload else 0


def _messages(steps: list[Step]) -> list[Message]:
    out: list[Message] = []
    for s in steps:
        if isinstance(s, Message):
            out.append(s)
        elif isinstance(s, Block):
            out += _messages(s.steps)
            for b in s.else_:
                out += _messages(b.steps)
    return out


def heads(spec: Spec) -> list[Head]:
    """Each participant's column, spaced so every message's label and payload card fits between its lifelines."""
    hs: list[Head] = []
    for n in spec.nodes:
        label = wrap(n.label, LABEL_PX, HEAD_TEXT_W, bold=True)
        tech = wrap(n.tech, TECH_PX, HEAD_TEXT_W) if n.tech else []
        w = max([HEAD_TILE] + [text_width(x, LABEL_PX, True) for x in label] + [text_width(x, TECH_PX) for x in tech])
        hs.append(Head(n.id, 0.0, w + 12, label, tech))
    at = {h.id: i for i, h in enumerate(hs)}
    need: dict[tuple[int, int], float] = {}
    for i in range(len(hs) - 1):
        need[(i, i + 1)] = (hs[i].w + hs[i + 1].w) / 2 + COL_GAP
    for m in _messages(spec.steps):
        a, b = at[m.from_], at[m.to]
        content = max(_label_w(m, spec.numbered), _card_w(m))
        if a == b:
            if a + 1 < len(hs):
                key = (a, a + 1)
                need[key] = max(need[key], SELF_W + 10 + content + SPAN_PAD)
            continue
        key = (min(a, b), max(a, b))
        need[key] = max(need.get(key, 0.0), content + 2 * SPAN_PAD)
    for i in range(1, len(hs)):
        hs[i].cx = hs[i - 1].cx + need[(i - 1, i)]
    for (lo, hi), d in sorted(need.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        short = d - (hs[hi].cx - hs[lo].cx)
        if short > 0:
            for h in hs[hi:]:
                h.cx += short
    return hs


def _message(c: Canvas, m: Message, cols: dict[str, Head], y: float, numbered: bool) -> float:
    c.count += 1
    c.styles.add(m.style)
    a, b = cols[m.from_].cx, cols[m.to].cx
    dash = ' stroke-dasharray="6 5"' if m.style == "reply" else ""
    head = "seq-filled" if m.style == "sync" else "seq-open"
    lw = _label_w(m, numbered)
    ya = y + 28
    if a == b:
        x0 = a + 8
        right = a + SELF_W + 10
        c.over.append(f'<path d="M{a:.1f},{ya:.1f} H{a + SELF_W:.1f} V{ya + SELF_H:.1f} H{a + 2:.1f}" fill="none" '
                      f'stroke="{LINE}" stroke-width="1.6" stroke-linejoin="round"{dash} marker-end="url(#{head})"/>')
        card_x = right
        bottom = ya + SELF_H
        c.reach(a, max(x0 + lw, right + _card_w(m)) + 6)
        room = lw + 40
    else:
        # The label and payload card sit at the sender's end, so they read with the call that carries them and stay
        # clear of the lifelines a long arrow passes.
        rightward = b > a
        x0 = a + SPAN_PAD if rightward else a - SPAN_PAD - lw
        end = b - 1.5 if rightward else b + 1.5
        c.over.append(f'<path d="M{a:.1f},{ya:.1f} H{end:.1f}" fill="none" stroke="{LINE}" stroke-width="1.6"'
                      f'{dash} marker-end="url(#{head})"/>')
        card_x = a + SPAN_PAD if rightward else a - SPAN_PAD - _card_w(m)
        bottom = ya
        c.reach(min(a, b), max(a, b))
        room = abs(b - a) - 8
    c.over.append(f'<rect x="{x0 - 4:.1f}" y="{y + 3:.1f}" width="{lw + 8:.1f}" height="{BADGE + 2}" rx="5" '
                  f'fill="#FFFFFF" fill-opacity="0.94"/>')
    tx = x0
    if numbered:
        cy = y + 4 + BADGE / 2
        c.over.append(f'<circle cx="{x0 + BADGE / 2:.1f}" cy="{cy:.1f}" r="{BADGE / 2}" fill="{LINE}"/>'
                      f'<text x="{x0 + BADGE / 2:.1f}" y="{cy + 3.8:.1f}" text-anchor="middle" font-size="10.5" '
                      f'font-weight="700" fill="#FFFFFF">{c.count}</text>')
        tx = x0 + BADGE + 6
    c.over.append(f'<text x="{tx:.1f}" y="{y + 4 + BADGE / 2 + MSG_PX * 0.36:.1f}" font-size="{MSG_PX}" '
                  f'font-weight="700" fill="{INK}" data-fit="{room:.0f}">{_t(m.label)}</text>')
    if m.payload:
        cw, ch = _card_w(m), _card_h(m)
        top = (ya + 9) if a != b else ya - 4
        c.over.append(f'<g class="payload"><rect x="{card_x:.1f}" y="{top:.1f}" width="{cw:.1f}" height="{ch:.1f}" '
                      f'rx="6" fill="#F8FAFC" stroke="#E2E8F0"/><rect x="{card_x:.1f}" y="{top:.1f}" width="3.5" '
                      f'height="{ch:.1f}" rx="1.5" fill="{ACCENT[m.style]}"/>')
        for k, line in enumerate(m.payload):
            c.over.append(f'<text x="{card_x + 12:.1f}" y="{top + PAY_PAD + k * PAY_LH + PAY_PX * 0.9:.1f}" '
                          f'font-family="{MONO}" font-size="{PAY_PX}" fill="#1E293B" xml:space="preserve" '
                          f'data-fit="{cw - 16:.0f}">{_t(line)}</text>')
        c.over.append("</g>")
        c.reach(card_x, card_x + cw)
        bottom = max(bottom, top + ch)
    return bottom + ROW_GAP


def _note(c: Canvas, n: Note, cols: dict[str, Head], y: float) -> float:
    xs = sorted(cols[o].cx for o in n.over)
    span = xs[-1] - xs[0]
    width = max(NOTE_W, span + 72) if len(xs) > 1 else NOTE_W
    lines = wrap(n.note, NOTE_PX, width - 24, max_lines=5)
    w = max(min(width, max(text_width(x, NOTE_PX) for x in lines) + 24), span + 48 if len(xs) > 1 else 0)
    x = (xs[0] + xs[-1]) / 2 - w / 2
    h = len(lines) * NOTE_LH + 14
    c.over.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="6" fill="#FFFBEB" '
                  f'stroke="#FCD34D"/>')
    for k, line in enumerate(lines):
        c.over.append(f'<text x="{x + w / 2:.1f}" y="{y + 7 + k * NOTE_LH + NOTE_PX * 0.95:.1f}" text-anchor="middle" '
                      f'font-size="{NOTE_PX}" fill="#78350F" data-fit="{w - 12:.0f}">{_t(line)}</text>')
    c.reach(x, x + w)
    return y + h + ROW_GAP


def _rows(c: Canvas, steps: list[Step], cols: dict[str, Head], y: float, numbered: bool) -> float:
    for s in steps:
        if isinstance(s, Message):
            y = _message(c, s, cols, y, numbered)
        elif isinstance(s, Note):
            y = _note(c, s, cols, y)
        else:
            y = _block(c, s, cols, y, numbered)
    return y


def _involved(steps: list[Step]) -> set[str]:
    out: set[str] = set()
    for s in steps:
        if isinstance(s, Message):
            out |= {s.from_, s.to}
        elif isinstance(s, Note):
            out |= set(s.over)
        else:
            out |= _involved(s.steps)
            for b in s.else_:
                out |= _involved(b.steps)
    return out


def _block(c: Canvas, b: Block, cols: dict[str, Head], y: float, numbered: bool) -> float:
    """A titled frame round its steps, wide enough for everything inside it (inner frames included)."""
    inner = Canvas(count=c.count, styles=c.styles)
    xs = [cols[i].cx for i in _involved([b])]
    inner.xmin, inner.xmax = min(xs) - 24, max(xs) + 24
    top = y
    y = _rows(inner, b.steps, cols, y + TAB_H + 14, numbered)
    dividers: list[tuple[float, str]] = []
    for other in b.else_:
        dividers.append((y - ROW_GAP / 2, other.label))
        y = _rows(inner, other.steps, cols, y - ROW_GAP / 2 + 24, numbered)
    bottom = y - ROW_GAP / 2 + 4
    tab = text_width(b.block, 12, True) + 22
    x0 = inner.xmin - FRAME_PAD
    x1 = max(inner.xmax + FRAME_PAD, x0 + tab + text_width(f"[{b.label}]", 12, True) + 24,
             *(x0 + text_width(f"[{t}]", 12, True) + 24 for _, t in dividers))
    tint = FRAME_TINT[b.block]
    frame = [f'<g class="frame" data-kind="{b.block}"><rect x="{x0:.1f}" y="{top:.1f}" width="{x1 - x0:.1f}" '
             f'height="{bottom - top:.1f}" rx="8" fill="{tint}" fill-opacity="0.04" stroke="{tint}" '
             f'stroke-opacity="0.75" stroke-width="1.3"/>'
             f'<path d="M{x0:.1f},{top + 8:.1f} q0,-8 8,-8 H{x0 + tab:.1f} V{top + TAB_H - 7:.1f} l-7,7 H{x0:.1f} z" '
             f'fill="{tint}"/><text x="{x0 + 10:.1f}" y="{top + 15.5:.1f}" font-size="12" font-weight="700" '
             f'fill="#FFFFFF">{_t(b.block)}</text><text x="{x0 + tab + 10:.1f}" y="{top + 15.5:.1f}" font-size="12" '
             f'font-weight="700" fill="#1E293B" data-fit="{x1 - x0 - tab - 14:.0f}">[{_t(b.label)}]</text>']
    for dy, label in dividers:
        frame.append(f'<path d="M{x0:.1f},{dy:.1f} H{x1:.1f}" stroke="{tint}" stroke-opacity="0.75" '
                     f'stroke-dasharray="6 4"/><text x="{x0 + 10:.1f}" y="{dy + 15:.1f}" font-size="12" '
                     f'font-weight="700" fill="#1E293B" data-fit="{x1 - x0 - 14:.0f}">[{_t(label)}]</text>')
    frame.append("</g>")
    c.under += frame + inner.under
    c.over += inner.over
    c.count = inner.count
    c.reach(x0, x1)
    return bottom + ROW_GAP


def _head(h: Head, n: Node, y: float) -> str:
    (top, bottom), name = icons.tile(n.kind, n.color, n.icon, n.tech, n.label)
    body, filled = icons.icon(name)
    x = h.cx - HEAD_TILE / 2
    out = [f'<g class="node" data-id="{_t(h.id)}"><rect x="{x:.1f}" y="{y:.1f}" width="{HEAD_TILE}" '
           f'height="{HEAD_TILE}" rx="14" fill="url(#g-{top[1:]}-{bottom[1:]})" filter="url(#lift)"/>']
    size = HEAD_ICON * (0.92 if filled else 1)
    at = f"translate({h.cx - size / 2:.1f},{y + (HEAD_TILE - size) / 2:.1f}) scale({size / 24:.4f})"
    paint = 'fill="#FFFFFF"' if filled else ('fill="none" stroke="#FFFFFF" stroke-width="1.7" stroke-linecap="round" '
                                             'stroke-linejoin="round"')
    out.append(f'<g transform="{at}" {paint}>{body}</g>')
    ty = y + HEAD_TILE + 8
    for line in h.label:
        ty += LABEL_LH
        out.append(f'<text x="{h.cx:.1f}" y="{ty - 4:.1f}" text-anchor="middle" font-size="{LABEL_PX}" '
                   f'font-weight="700" fill="{INK}" data-fit="{h.w:.0f}">{_t(line)}</text>')
    for line in h.tech:
        ty += TECH_LH
        out.append(f'<text x="{h.cx:.1f}" y="{ty - 3:.1f}" text-anchor="middle" font-size="{TECH_PX}" '
                   f'fill="{MUTED}" data-fit="{h.w:.0f}">{_t(line)}</text>')
    out.append("</g>")
    return "".join(out)


@dataclass
class Drawn:
    svg: str
    width: float
    height: float
    problems: list[str]


def render(spec: Spec) -> Drawn:
    """Lay out and draw a sequence diagram; problems lists what the checks found (empty: it passed)."""
    hs = heads(spec)
    cols = {h.id: h for h in hs}
    nodes = {n.id: n for n in spec.nodes}
    title_h = MARGIN + TITLE_PX + (12 + SUBTITLE_PX if spec.subtitle else 0) + 30
    head_h = HEAD_TILE + 8 + max(len(h.label) * LABEL_LH + len(h.tech) * TECH_LH for h in hs)
    c = Canvas(xmin=min(h.cx - h.w / 2 for h in hs), xmax=max(h.cx + h.w / 2 for h in hs))
    first = title_h + head_h + 18
    last = _rows(c, spec.steps, cols, first, spec.numbered)
    life_end = last + 4
    legend = [s for s in ("sync", "async", "reply") if s in c.styles] if spec.legend and len(c.styles) > 1 else []
    legend_w = sum(44 + text_width(LEGEND[s], 12) + 28 for s in legend)
    content_w = c.xmax - c.xmin
    width = max(content_w, text_width(spec.title, TITLE_PX, True), text_width(spec.subtitle, SUBTITLE_PX),
                legend_w) + 2 * MARGIN
    height = life_end + (LEGEND_H + 10 if legend else 0) + MARGIN
    dx = MARGIN - c.xmin + (width - 2 * MARGIN - content_w) / 2
    grads = {icons.tile(n.kind, n.color, n.icon)[0] for n in spec.nodes}
    defs = ['<filter id="lift" x="-20%" y="-20%" width="140%" height="150%"><feDropShadow dx="0" dy="3" '
            'stdDeviation="3.5" flood-color="#0F172A" flood-opacity="0.18"/></filter>',
            f'<marker id="seq-filled" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
            f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{LINE}"/></marker>',
            f'<marker id="seq-open" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" '
            f'orient="auto-start-reverse"><path d="M1,1 L9,5 L1,9" fill="none" stroke="{LINE}" stroke-width="1.6" '
            f'stroke-linecap="round" stroke-linejoin="round"/></marker>']
    for top, bottom in sorted(grads):
        defs.append(f'<linearGradient id="g-{top[1:]}-{bottom[1:]}" x1="0" y1="0" x2="0" y2="1">'
                    f'<stop offset="0" stop-color="{top}"/><stop offset="1" stop-color="{bottom}"/></linearGradient>')
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
           f'viewBox="0 0 {width:.0f} {height:.0f}" font-family="{FONT}" role="img" aria-label="{_t(spec.title)}">',
           f"<title>{_t(spec.title)}</title><defs>{''.join(defs)}</defs>",
           f'<rect width="{width:.0f}" height="{height:.0f}" fill="#FFFFFF"/>',
           f'<text x="{width / 2:.1f}" y="{MARGIN + TITLE_PX:.1f}" text-anchor="middle" font-size="{TITLE_PX}" '
           f'font-weight="800" fill="{INK}" data-fit="{width - 2 * MARGIN:.0f}">{_t(spec.title)}</text>']
    if spec.subtitle:
        out.append(f'<text x="{width / 2:.1f}" y="{MARGIN + TITLE_PX + 12 + SUBTITLE_PX:.1f}" text-anchor="middle" '
                   f'font-size="{SUBTITLE_PX}" fill="{MUTED}" data-fit="{width - 2 * MARGIN:.0f}">'
                   f'{_t(spec.subtitle)}</text>')
    out.append(f'<g transform="translate({dx:.1f},0)">')
    for h in hs:
        out.append(f'<path d="M{h.cx:.1f},{title_h + head_h + 4:.1f} V{life_end:.1f}" stroke="{LIFELINE}" '
                   f'stroke-width="1.5" stroke-dasharray="5 5"/>')
    out += c.under + c.over
    for h in hs:
        out.append(_head(h, nodes[h.id], title_h))
    out.append("</g>")
    x: float = MARGIN
    y = height - MARGIN - LEGEND_H / 2 + 6
    for style in legend:
        dash = ' stroke-dasharray="6 5"' if style == "reply" else ""
        mark = "seq-filled" if style == "sync" else "seq-open"
        out.append(f'<path d="M{x:.1f},{y:.1f} h34" stroke="{LINE}" stroke-width="1.6"{dash} '
                   f'marker-end="url(#{mark})"/><text x="{x + 44:.1f}" y="{y + 4:.1f}" font-size="12" '
                   f'fill="{MUTED}">{LEGEND[style]}</text>')
        x += 44 + text_width(LEGEND[style], 12) + 28
    out.append("</svg>")
    problems = []
    if width > MAX_WIDTH:
        problems.append(f"the diagram is {width:.0f} px wide (at most {MAX_WIDTH}): use fewer participants, shorter "
                        f"labels or shorter payload lines, or split the interaction")
    return Drawn("".join(out), width, height, problems)
