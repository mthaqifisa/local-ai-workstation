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


class Page(_Action):
    """Open the page with this name (made when there is none); the rest of the turn draws there. At most one a turn,
    always applied first."""

    op: Literal["page"]
    name: Annotated[str, Field(min_length=1, max_length=80)]


Action = Annotated[Create | Update | Move | Connect | Label | Delete | Mockup | Page, Field(discriminator="op")]
KINDS: tuple[str, ...] = Kind.__args__  # type: ignore[attr-defined]


class Reply(BaseModel):
    """What one board turn returns: words for the owner (spoken in voice mode) and the edits."""

    model_config = ConfigDict(extra="forbid")
    say: Annotated[str, Field(max_length=4000)] = ""
    actions: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ACTIONS * 2)


_ACTION: TypeAdapter[Create | Update | Move | Connect | Label | Delete | Mockup | Page] = TypeAdapter(Action)

# A JSON schema the providers can enforce (structured output); each action is checked again below either way.
REPLY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "actions": {"type": "array", "items": {"type": "object", "properties": {
            "op": {"type": "string",
                   "enum": ["create", "update", "move", "connect", "label", "delete", "mockup", "page"]},
            "ref": {"type": "string"}, "id": {"type": "string"}, "kind": {"type": "string"},
            "x": {"type": "number"}, "y": {"type": "number"}, "w": {"type": "number"}, "h": {"type": "number"},
            "text": {"type": "string"}, "color": {"type": "string"},
            "from": {"type": "string"}, "to": {"type": "string"}, "in": {"type": "string"},
            "html": {"type": "string"}, "name": {"type": "string"},
            "notes": {"type": "array", "items": {"type": "string"}}},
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


def check(reply: Reply, known_ids: set[str]) -> Checked:
    """Keep each action that is well formed and names only shapes on the board or created earlier this turn."""
    known = set(known_ids)
    deleted: set[str] = set()
    mockups = 0
    ok: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    # A page first, then new shapes (frames before what goes in them): models often connect screens before listing
    # the last one, or list a frame after its contents. Their own order is kept otherwise.
    raws = [_normalise(r) for r in reply.actions[:MAX_ACTIONS * 2]]

    def rank(r: Any) -> int:
        op = r.get("op") if isinstance(r, dict) else None
        if op == "page":
            return 0
        if op == "create" and r.get("kind") == "frame":
            return 1
        return 2 if op in ("create", "mockup") else 3

    raws = sorted(raws, key=rank)  # stable: the model's order within each group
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
            if pages > 1:
                rejected.append({"action": raw, "reason": "one page a turn"})
                continue
        if isinstance(action, Mockup):
            mockups += 1
            if mockups > MAX_MOCKUPS:
                rejected.append({"action": {**raw, "html": "…"},
                                 "reason": f"more than {MAX_MOCKUPS} mockups in one turn"})
                continue
        targets = ([action.from_, action.to] if isinstance(action, Connect)
                   else ([action.in_] if action.in_ else []) if isinstance(action, Create | Mockup)
                   else [] if isinstance(action, Page) else [action.id])
        missing = [t for t in targets if t not in known or t in deleted]
        if missing:
            rejected.append({"action": raw, "reason": f"unknown shape id {missing[0]}"})
            continue
        new = action.ref if isinstance(action, Create | Connect | Mockup) else None
        if new is not None and new in known:
            rejected.append({"action": raw, "reason": f"id {new} is already on the board"})
            continue
        if new is not None:
            known.add(new)
        if isinstance(action, Delete):
            deleted.add(action.id)
        ok.append(action.model_dump(by_alias=True, exclude_none=True))
    return Checked(say=reply.say.strip(), actions=ok, rejected=rejected)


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
    made = [a for a in checked.actions if a.get("op") in ("create", "image", "mockup")]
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
