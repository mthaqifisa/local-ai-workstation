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


Action = Annotated[Create | Update | Move | Connect | Label | Delete | Mockup, Field(discriminator="op")]


class Reply(BaseModel):
    """What one board turn returns: words for the owner (spoken in voice mode) and the edits."""

    model_config = ConfigDict(extra="forbid")
    say: Annotated[str, Field(max_length=4000)] = ""
    actions: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_ACTIONS * 2)


_ACTION: TypeAdapter[Create | Update | Move | Connect | Label | Delete | Mockup] = TypeAdapter(Action)

# A JSON schema the providers can enforce (structured output); each action is checked again below either way.
REPLY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "actions": {"type": "array", "items": {"type": "object", "properties": {
            "op": {"type": "string", "enum": ["create", "update", "move", "connect", "label", "delete", "mockup"]},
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
    # New shapes first: models often connect screens before listing the last one. Their own order is kept otherwise.
    raws = reply.actions[:MAX_ACTIONS * 2]
    makes = [r for r in raws if isinstance(r, dict) and r.get("op") in ("create", "mockup")]
    raws = makes + [r for r in raws if not (isinstance(r, dict) and r.get("op") in ("create", "mockup"))]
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
        if isinstance(action, Mockup):
            mockups += 1
            if mockups > MAX_MOCKUPS:
                rejected.append({"action": {**raw, "html": "…"},
                                 "reason": f"more than {MAX_MOCKUPS} mockups in one turn"})
                continue
        targets = ([action.from_, action.to] if isinstance(action, Connect)
                   else ([action.in_] if action.in_ else []) if isinstance(action, Create | Mockup) else [action.id])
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
