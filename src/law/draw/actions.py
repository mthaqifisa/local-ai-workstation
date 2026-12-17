"""The board AI's actions: canvas-neutral edits, checked before any reaches the board (ADR-0037).

The model never drives a mouse and never writes canvas records. It returns a list of these actions; LAW validates
them against the shapes it was shown, and the board page applies the valid ones through one small canvas-specific
module (tldraw today; Excalidraw could replace it without touching this file).
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from law.diagram import spec as diagram_spec

Kind = Literal["box", "ellipse", "diamond", "cloud", "text", "note", "frame"]
Color = Literal["black", "grey", "blue", "light-blue", "green", "light-green", "red", "light-red", "orange", "yellow",
                "violet", "light-violet"]
Coord = Annotated[float, Field(ge=-100_000, le=100_000)]
Size = Annotated[float, Field(gt=0, le=20_000)]
Text = Annotated[str, Field(max_length=2000)]
Ref = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9:_\-]+$")]

MAX_ACTIONS = 60
MAX_HTML = 60_000  # one screen's markup
MAX_MOCKUPS = 6  # pictures per turn (each is rendered, then sent to every screen)
MAX_PAGES = 5  # pages one turn may open ("page 1 ..., on the 2nd page ..., on the 3rd page ...")


class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Create(_Action):
    op: Literal["create"]
    ref: Ref = Field(description="a new id for this shape, used by later actions in the same turn")
    kind: Kind
    x: Coord
    y: Coord
    w: Size = 200
    h: Size = 100
    text: Text = ""
    color: Color = "black"
    in_: Ref | None = Field(default=None, alias="in",
                            description="a frame (id or earlier ref) to put it inside; x/y stay page coordinates")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Update(_Action):
    op: Literal["update"]
    id: Ref
    text: Text | None = None
    color: Color | None = None
    w: Size | None = None
    h: Size | None = None


class Move(_Action):
    op: Literal["move"]
    id: Ref
    x: Coord
    y: Coord


class Connect(_Action):
    op: Literal["connect"]
    ref: Ref | None = Field(default=None, description="optional id for the new arrow")
    from_: Ref = Field(alias="from")
    to: Ref
    text: Text = ""
    color: Color = "black"

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Mockup(_Action):
    """A screen drawn properly: HTML that LAW renders to a picture (law.draw.render) and puts on the board as an image
    the owner can sketch over. The board only ever receives the picture, as an `image` action."""

    op: Literal["mockup"]
    ref: Ref = Field(description="a new id for the picture, used by later actions in the same turn")
    x: Coord
    y: Coord
    w: Annotated[float, Field(ge=200, le=1600)] = 390
    h: Annotated[float, Field(ge=200, le=2400)] = 844
    html: Annotated[str, Field(min_length=1, max_length=MAX_HTML)]
    name: Annotated[str, Field(max_length=120)] = "Mockup"
    notes: Annotated[list[Annotated[str, Field(max_length=240)]], Field(max_length=8)] = Field(
        default_factory=list, description="numbered notes beside the screen; <span class=pin>n</span> marks the part")
    in_: Ref | None = Field(default=None, alias="in", description="a frame to put it inside")

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Label(_Action):
    op: Literal["label"]
    id: Ref
    text: Text


class Delete(_Action):
    op: Literal["delete"]
    id: Ref


class Architecture(_Action):
    """An architecture diagram (law.diagram, ADR-0038): the AI names the parts and flows, LAW lays it out and draws it
    in its house style, and the board gets the picture. Its spec travels in the picture's name, so a later turn can
    read it back and redraw it with `replace`."""

    op: Literal["architecture"]
    ref: Ref = Field(description="a new id for the picture")
    spec: dict[str, Any]
    x: Coord | None = None  # left out: LAW puts it in empty space
    y: Coord | None = None
    replace: Ref | None = Field(default=None, description="an architecture picture on the board to redraw in place")


class Page(_Action):
    """Open the page with this name (made when there is none); the actions after it, up to the next page, draw there.
    Up to MAX_PAGES a turn; what comes before the first page goes on the first page."""

    op: Literal["page"]
    name: Annotated[str, Field(min_length=1, max_length=80)]


Action = Annotated[Create | Update | Move | Connect | Label | Delete | Mockup | Page | Architecture,
                   Field(discriminator="op")]
KINDS: tuple[str, ...] = Kind.__args__  # type: ignore[attr-defined]


class Reply(BaseModel):
    """What one board turn returns: words for the owner (spoken in voice mode) and the edits."""

    model_config = ConfigDict(extra="forbid")
    say: Annotated[str, Field(max_length=4000)] = ""
    actions: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ACTIONS * 2)


_ACTION: TypeAdapter[Create | Update | Move | Connect | Label | Delete | Mockup | Page | Architecture] = \
    TypeAdapter(Action)
ARCH_PREFIX = "architecture: "  # an architecture picture's name: this, then its spec as compact JSON

# A JSON schema the providers can enforce (structured output); each action is checked again below either way.
REPLY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "actions": {"type": "array", "items": {"type": "object", "properties": {
            "op": {"type": "string",
                   "enum": ["create", "update", "move", "connect", "label", "delete", "mockup", "page",
                            "architecture"]},
            "ref": {"type": "string"}, "id": {"type": "string"}, "kind": {"type": "string"},
            "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"},
            "text": {"type": "string"}, "color": {"type": "string"},
            "from": {"type": "string"}, "to": {"type": "string"}, "in": {"type": "string"},
            "html": {"type": "string"}, "name": {"type": "string"},
            "notes": {"type": "array", "items": {"type": "string"}},
            "spec": {"type": "object"}, "replace": {"type": "string"}},
            "required": ["op"], "additionalProperties": False}},
    },
    "required": ["say", "actions"],
    "additionalProperties": False,
}


class Checked(BaseModel):
    say: str
    actions: list[dict[str, Any]]  # valid actions, normalised (aliases resolved, defaults filled)
    rejected: list[dict[str, Any]]  # {"action": ..., "reason": ...}


FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def parse_reply(text: str) -> Reply:
    """The model's JSON reply. Tolerates a code fence or words around the object; anything else is an error."""
    raw = FENCE.sub("", text.strip())
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("the AI did not answer with JSON") from None
        try:
            data = json.loads(raw[start:end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError(f"the AI's JSON is broken: {exc.msg}") from exc
    try:
        return Reply.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"the AI's reply has the wrong shape: {exc.errors()[0]['msg']}") from exc


def check(reply: Reply, known_ids: set[str], page_ids: dict[str, set[str]] | None = None) -> Checked:
    """Keep each action that is well formed and names only shapes on the board or created earlier this turn.
    known_ids: the shapes on the owner's page; page_ids: every page's shapes by name, so a turn that opens another
    page can work on what is there."""
    pages_known = page_ids or {}
    known = set(known_ids)
    deleted: set[str] = set()
    mockups = 0
    ok: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    # Each page, then its new shapes (frames before what goes in them): models often connect screens before listing
    # the last one, or list a frame after its contents. Their own order is kept otherwise.
    raws = _in_page_order([_normalise(r) for r in reply.actions[:MAX_ACTIONS * 2]])
    pages = 0
    for raw in raws:
        if len(ok) >= MAX_ACTIONS:
            rejected.append({"action": raw, "reason": f"more than {MAX_ACTIONS} actions in one turn"})
            continue
        try:
            action = _ACTION.validate_python(raw)
        except ValidationError as exc:
            err = exc.errors()[0]
            where = ".".join(str(p) for p in err["loc"][1:]) or "action"
            rejected.append({"action": raw, "reason": f"{where}: {err['msg']}"})
            continue
        if isinstance(action, Page):
            pages += 1
            if pages > MAX_PAGES:
                rejected.append({"action": raw, "reason": f"more than {MAX_PAGES} pages in one turn"})
                continue
            # an arrow never crosses pages: what this turn made on an earlier page is out of reach; what comes before
            # the first page is drawn on it, so the owner's page stays in reach there
            there = pages_known.get(action.name, set())
            known = (there | set(known_ids) if pages == 1 else set(there)) - deleted
        if isinstance(action, Mockup):
            mockups += 1
            if mockups > MAX_MOCKUPS:
                rejected.append({"action": {**raw, "html": "…"},
                                 "reason": f"more than {MAX_MOCKUPS} mockups in one turn"})
                continue
        if isinstance(action, Architecture):
            try:
                diagram_spec.parse(fitted(action.spec))
            except ValueError as exc:
                rejected.append({"action": raw, "reason": f"spec: {exc}"})
                continue
        targets = ([action.from_, action.to] if isinstance(action, Connect)
                   else ([action.replace] if action.replace else []) if isinstance(action, Architecture)
                   else ([action.in_] if action.in_ else []) if isinstance(action, Create | Mockup)
                   else [] if isinstance(action, Page) else [action.id])
        missing = [t for t in targets if t not in known or t in deleted]
        if missing:
            rejected.append({"action": raw, "reason": f"unknown shape id {missing[0]}"})
            continue
        new = action.ref if isinstance(action, Create | Connect | Mockup | Architecture) else None
        if new is not None and new in known:
            rejected.append({"action": raw, "reason": f"id {new} is already on the board"})
            continue
        if new is not None:
            known.add(new)
        if isinstance(action, Delete):
            deleted.add(action.id)
        ok.append(action.model_dump(by_alias=True, exclude_none=True))
    return Checked(say=reply.say.strip(), actions=ok, rejected=rejected)


_SPARE = {"and", "or", "the", "a", "an", "of", "to", "with", "for", "in", "on"}


def shorten(text: str, limit: int) -> str:
    """Text cut to `limit` characters at a word boundary, without a dangling "and"; a question keeps its mark."""
    mark = "?" if text.rstrip().endswith("?") else ""
    words = text[: limit - len(mark) + 1].split()
    if len(" ".join(words)) > limit - len(mark):
        words = words[:-1]
    while words and words[-1].lower().strip(",;:-") in _SPARE:
        words.pop()
    return (" ".join(words).rstrip(",;:- ") + mark) if words else text[:limit]


def fitted(spec: dict[str, Any]) -> dict[str, Any]:
    """A diagram spec whose only faults are words over a length limit, with those words shortened in place (2026-12-17:
    two flows dropped for a 41-character decision label, and the repair round left them so). Any other fault is
    kept for the check to report."""
    for _ in range(20):
        try:
            diagram_spec.Spec.model_validate(spec)
            return spec
        except ValidationError as exc:
            errors = exc.errors()
        if any(e["type"] != "string_too_long" for e in errors):
            return spec
        for e in errors:
            *path, last = e["loc"]
            at: Any = spec
            for key in path:
                at = at[key]
            at[last] = shorten(str(at[last]), int(e["ctx"]["max_length"]))
    return spec


def _rank(r: Any) -> int:
    op = r.get("op") if isinstance(r, dict) else None
    if op == "page":
        return 0
    if op == "create" and r.get("kind") == "frame":
        return 1
    return 2 if op in ("create", "mockup", "architecture") else 3


def _in_page_order(raws: list[Any]) -> list[Any]:
    """Split the turn at each page (what comes before the first page belongs to it) and sort each part by _rank,
    keeping the model's order within a rank. Pages past MAX_PAGES keep their place, for check() to reject."""
    parts: list[list[Any]] = [[]]
    for r in raws:
        if isinstance(r, dict) and r.get("op") == "page" and any(
                isinstance(x, dict) and x.get("op") == "page" for x in parts[-1]):
            parts.append([])
        parts[-1].append(r)
    return [r for part in parts for r in sorted(part, key=_rank)]


def _normalise(raw: Any) -> Any:
    """Models sometimes name the shape as the op ({"op": "frame", ...}, {"op": "box", ...}): that is a create."""
    if isinstance(raw, dict) and raw.get("op") in KINDS:
        return {**raw, "op": "create", "kind": raw["op"]}
    return raw


CLEAR_GAP = 300  # between what is on the board and a new drawing moved below it


def clear_of(checked: Checked, shapes: list[dict[str, Any]]) -> Checked:
    """Move a new drawing (pictures, or three or more new shapes) into empty space when it would cover what is on the
    board: the whole group keeps its layout and goes below the existing work, lined up with its left edge. A single
    note or label stays where the AI put it (it may be meant to sit on a screen), and a turn on a new page is left
    alone (the page is empty)."""
    if any(a.get("op") == "page" for a in checked.actions):
        return checked
    gone = {a["id"] for a in checked.actions if a.get("op") == "delete"}
    shapes = [s for s in shapes if s.get("id") not in gone]  # a picture redrawn in place does not count
    made = [a for a in checked.actions if a.get("op") in ("create", "image", "mockup") and not a.get("replaced")]
    top = [a for a in made if "in" not in a]
    drawing = len(made) >= 3 or any(a.get("op") in ("image", "mockup") or a.get("kind") == "frame" for a in top)
    old = [(float(s["x"]), float(s["y"]), float(s["w"]), float(s["h"])) for s in shapes
           if s.get("w") and s.get("h") and s.get("kind") != "arrow"]
    new = [(float(a["x"]), float(a["y"]), float(a.get("w", 200)), float(a.get("h", 100))) for a in top]
    if not drawing or not old or not new:
        return checked
    pad = 40

    def hits(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
        return a[0] < b[0] + b[2] + pad and b[0] < a[0] + a[2] + pad and a[1] < b[1] + b[3] + pad and \
            b[1] < a[1] + a[3] + pad

    if not any(hits(n, o) for n in new for o in old):
        return checked
    dx = min(o[0] for o in old) - min(n[0] for n in new)
    dy = max(o[1] + o[3] for o in old) + CLEAR_GAP - min(n[1] for n in new)
    ids = {id(a) for a in made}  # frames' contents move with them: their x/y are page coordinates too
    moved = [{**a, "x": a["x"] + dx, "y": a["y"] + dy} if id(a) in ids else a for a in checked.actions]
    return checked.model_copy(update={"actions": moved})


def in_place(checked: Checked, shapes: list[dict[str, Any]]) -> Checked:
    """An architecture picture redrawn with `replace` takes the old one's place (unless the AI gave x/y), and the old
    picture is deleted in the same turn; a new one with no x/y starts at 0,0 for clear_of to move into empty space."""
    where = {str(s["id"]): (float(s["x"]), float(s["y"])) for s in shapes}
    out: list[dict[str, Any]] = []
    for a in checked.actions:
        if a.get("op") != "image" or ("replace" not in a and a.get("x") is not None and a.get("y") is not None):
            out.append(a)
            continue
        old = a.pop("replace", None)
        x, y = where.get(old, (0.0, 0.0)) if old else (0.0, 0.0)
        a = {**a, "x": a["x"] if a.get("x") is not None else x, "y": a["y"] if a.get("y") is not None else y}
        if old:
            out += [{**a, "replaced": True}, {"op": "delete", "id": old}]
        else:
            out.append(a)
    return checked.model_copy(update={"actions": out})


def stacked(checked: Checked) -> Checked:
    """Pictures made in one turn never cover each other: the AI does not know how big a rendered diagram is, so one
    that would land on an earlier one goes below it (2026-12-11: a flowchart drawn over the swimlane flow above it).
    A picture redrawn in place keeps its place. The turn's other new shapes count too (2026-12-17: a flow diagram at
    0,0 went under a frame the AI made there and was cut to the frame's size)."""
    placed: list[tuple[float, float, float, float]] = []
    out: list[dict[str, Any]] = []
    for a in checked.actions:
        if a.get("op") == "page":  # a new page starts empty
            placed = []
        if a.get("op") == "create" and "in" not in a and a.get("kind") != "note":
            placed.append((float(a["x"]), float(a["y"]), float(a.get("w", 200)), float(a.get("h", 100))))
        if a.get("op") != "image" or "in" in a:
            out.append(a)
            continue
        x, y, w, h = float(a["x"]), float(a["y"]), float(a.get("w", 200)), float(a.get("h", 100))
        if not a.get("replaced"):
            while True:
                hit = [b for b in placed if x < b[0] + b[2] + 40 and b[0] < x + w + 40 and y < b[1] + b[3] + 40
                       and b[1] < y + h + 40]
                if not hit:
                    break
                y = max(b[1] + b[3] for b in hit) + CLEAR_GAP
        placed.append((x, y, w, h))
        out.append({**a, "y": y})
    return checked.model_copy(update={"actions": out})


def place(checked: Checked, shapes: list[dict[str, Any]], pages: dict[str, list[dict[str, Any]]] | None = None) \
        -> Checked:
    """Where a turn's new work goes, as the board takes it: redrawn pictures in place, pictures clear of each other,
    each page's new drawing clear of what is already on that page. shapes: the owner's page; pages: every page's
    shapes by name (the owner's included)."""
    on = pages or {}
    every = shapes + [s for name in on for s in on[name]]
    checked = stacked(in_place(checked, every))
    parts: list[list[dict[str, Any]]] = [[]]
    for a in checked.actions:
        if a.get("op") == "page":
            parts.append([])
        parts[-1].append(a)
    out: list[dict[str, Any]] = []
    for part in parts:
        if part and part[0].get("op") == "page":
            head, body, there = part[:1], part[1:], on.get(str(part[0]["name"]), [])
        else:
            head, body, there = [], part, shapes
        out += head + clear_of(checked.model_copy(update={"actions": body}), there).actions
    return for_board(checked.model_copy(update={"actions": out}))


def for_board(checked: Checked) -> Checked:
    """The actions as the board takes them (LAW's own bookkeeping keys removed)."""
    return checked.model_copy(update={"actions": [{k: v for k, v in a.items() if k != "replaced"}
                                                  for a in checked.actions]})
