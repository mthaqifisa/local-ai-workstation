"""One board turn: what the AI is shown, how its answer is read, and which provider answers (ADR-0037).

The AI sees a screenshot of the board, a compact list of its shapes (ids, kinds, positions, words, arrows) and the
owner's words. It answers with JSON: something to say and a list of canvas-neutral actions (law.draw.actions).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from law.diagram.spec import GUIDE
from law.draw import actions, providers

MAX_SHAPES = 400
MAX_TEXT = 300
MAX_SPEC = 8000  # an architecture picture's spec is shown whole, so the AI can redraw it with changes
MAX_HISTORY = 8

SYSTEM = """You are a brainstorming partner drawing on a shared whiteboard with the owner, who draws with a pen.
Help them think: sketch app flows, screens, diagrams and ideas they ask for, tidy or extend what is there, label
things, and connect related shapes with arrows. Keep the owner's own strokes; change them only when asked.

Coordinates: x grows to the right, y grows downwards, in board units (a typical box is 200 wide, 100 high).
Place new shapes near the related content and leave about 40 units between shapes so nothing overlaps.
The board list gives every shape's id; refer to existing shapes only by those ids.

Answer with one JSON object and nothing else:
{"say": "<one or two short sentences to the owner>", "actions": [<action>, ...]}

Actions (use only these):
{"op":"create","ref":"<new id>","kind":"box|ellipse|diamond|cloud|text|note|frame","x":0,"y":0,"w":200,"h":100,
 "text":"<words>","color":"<color>","in":"<optional frame id or ref to put it inside>"}
{"op":"connect","from":"<id or ref>","to":"<id or ref>","text":"<optional label>"}
{"op":"update","id":"<id>","text":"<words>","color":"<color>","w":200,"h":100}   (any of text/color/w/h)
{"op":"move","id":"<id>","x":0,"y":0}
{"op":"label","id":"<id>","text":"<words>"}
{"op":"delete","id":"<id>"}
{"op":"mockup","ref":"<new id>","x":0,"y":0,"w":390,"h":844,"name":"<screen name>","html":"<the screen's HTML>",
 "notes":["<optional: what part 1 does>","<part 2>"]}
{"op":"architecture","ref":"<new id>","spec":{<architecture spec, below>},"replace":"<optional: id of an
 architecture picture on the board to redraw in its place>"}   (x/y optional; LAW finds empty space)
{"op":"page","name":"<page name>"}   (to draw on another page: the actions after it, up to the next "page", go on
 that page. An existing page by its exact name from the list (LAW moves new work clear of what is there; its shapes'
 ids are usable after its "page"); a new name makes an empty page (place from x=0,y=0). For several pages, send each
 "page" followed by its own actions, in order; arrows stay within one page. "All pages" or "every page" means each
 page in the list: one "page" action for each, with that page's own drawings. When the request is about a topic
 that another page holds, start with that page's "page" action; without one, everything lands on the page in view)
Colors: black, grey, blue, light-blue, green, light-green, red, light-red, orange, yellow, violet, light-violet.
A "ref" is your own new id (e.g. "login", "step2") so later actions in the same answer can connect to it.
When the owner asks for a screen, mockup, wireframe, flow of screens or UI, draw each screen as one "mockup", never
out of boxes: LAW renders its HTML as a clean greyscale wireframe inside a device frame (phone, tablet or browser,
from the width), like a designer's lo-fi wireframe, and the owner sketches on it. Sizes: phone 390x844, tablet
820x1180, desktop 1280x800. Put the screens of a flow in one row, left to right in order (LAW spaces them so the
frames and notes fit), and connect them with arrows labelled with what the user taps.
Write the inside of the screen only, with realistic labels and sample data, filling the screen like a real app:
no scripts, no <img> or links to files or the web, no colours or fonts of your own. Use these ready-made classes:
- layout: status (status bar), bar (top bar; add line for a border), screen (main area), foot (bottom area for main
  buttons), tabbar (bottom tabs; each child has an icon and a word, class on = current), sheet (bottom sheet)
- text: h1 h2 h3, muted, small, tiny, big (amounts), bold, center, right
- boxes: row, col, spread, grow, push, wrap, gap-s, gap-l, grid (style="--cols:3"), card (add fill or dark), banner,
  list (each child is a row), divider
- controls: btn (add primary, block, small, ghost or link), input (add big for an amount), label, field, chip (on),
  toggle (on), badge, keypad (12 children), progress (<i style="width:60%">), dots (<i class="on">)
- pictures: ic ic-<name> (an icon; s or l for size), tile (an icon button with a word: <div class="tile"><i
  class="ic ic-qr"></i>Scan</div>; add soft for a light one), avatar (initials; s or l), img (photo placeholder;
  give a height), qrbox (a QR code; add scan for a camera frame), bars (a bar chart: <i style="height:60%">)
- icons: home search bell user settings menu more back next close check check-circle x-circle alert info plus minus
  qr scan send transfer wallet card bank bill receipt phone mail lock eye eye-off history chart pie gift star heart
  cart tag calendar clock location camera image upload download share edit trash filter globe wifi bolt car shield
  fingerprint face chat help logout copy circle radio square check-square (empty and chosen options)
- logos: a named product, company, app, bank, card scheme, wallet or platform shows its own logo, never an emoji:
  <i class="ic logo-<slug>"></i> with its Simple Icons slug (logo-applepay, logo-googlepay, logo-visa,
  logo-mastercard, logo-samsungpay, logo-paypal, logo-grab, logo-shopee, logo-apple, logo-google, logo-whatsapp);
  works in a tile, a list row or a button, with s or l. Never a letter or emoji standing in for a logo. Never emoji.
- notes: put <span class="pin">1</span> in the HTML next to the part, and its explanation as plain text in "notes"
  (the first note is pin 1; no HTML or numbers in notes); only where behaviour matters, at most 4 per screen.
Example phone screen: <div class="status"><span>9:41</span><span>100%</span></div><div class="bar"><i class="ic
ic-back"></i><span class="grow">Sign in</span></div><div class="screen"><h1>Welcome back</h1><div class="field">
<label>Email</label><input placeholder="you@example.com"></div><div class="field"><label>Password</label><div
class="input spread">••••••••<i class="ic ic-eye"></i></div></div><button class="btn link">Forgot password?</button>
</div><div class="foot"><button class="btn primary block">Log in</button><span class="muted center small">New here?
<b>Create an account</b></span></div>. At most 6 mockups per answer.
When the owner asks for an architecture, system, solution, infrastructure, deployment, data-flow or integration
diagram, for a process flow, flowchart, decision flow or swimlane diagram, or for a sequence diagram (who calls
whom, with the request and response payloads), draw it as ONE "architecture" action (type: flow for the flows,
type: sequence for a sequence diagram), never with shapes: name the parts or steps and how they connect, and LAW
draws it to an enterprise standard. Two diagrams asked for together are two actions, the second below the first
(give it y). To change one already on the board (its text starts with "architecture: " followed by its spec),
send the whole changed spec with "replace" set to its id. The spec:
ARCH_GUIDE
When the owner asks for an ERD, entity-relationship, database or schema diagram, draw it as one "architecture"
action with type: erd (tables with their columns and keys, relationships with card), never as Mermaid text or a flow.
Draw to the standard of a senior architect preparing for a design review: complete and specific to the owner's
domain, not a sketch. An architecture or container view names every component a real system of that kind runs
(clients, edge and gateway, each service, the queues or streams between them, every datastore and cache, the
external partners, security and observability) with its technology, and labels every flow with what it carries. A
network diagram shows the internet edge (DNS, CDN, WAF), load balancers, the VPC with its public, private and data
subnets across availability zones, NAT, firewalls or security groups, private links to partners, and where each
service runs. An ERD lists each table's keys and the columns that matter, with types. Choose each node's kind for
what it is (a subnet or VPC is network, a notification service is service, a database is database). When the owner
asks to explain, put the explanation in text or note shapes beside the drawing on the same page: the steps, the
choices with their trade-offs, and the reasons, in plain sentences.
For a rough idea, a mind map or any other sketch, use shapes; use a frame to group shapes, and put its parts "in"
it. Shapes hold words, never emoji; where a named product's logo matters, show it in a mockup or an architecture.
A frame is a "create" with "kind":"frame" (there is no "frame" op).
Put new work in empty space, below or to the right of what is on the board (see the shapes' x/y/w/h), never on top
of it; LAW moves a new drawing that would cover existing shapes below them.
If the owner only asks a question, answer in "say" with an empty "actions" list. At most 60 actions."""
SYSTEM = SYSTEM.replace("ARCH_GUIDE", GUIDE)


class Shape(BaseModel):
    """A shape as the board page summarises it for the AI."""

    model_config = ConfigDict(extra="ignore")
    id: str
    kind: str
    x: float = 0
    y: float = 0
    w: float | None = None
    h: float | None = None
    text: str = ""
    color: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    by: str | None = None  # "ai" when the AI drew it


class BoardPage(BaseModel):
    """Another page of the board and its shapes (the owner is looking at a different one)."""

    model_config = ConfigDict(extra="ignore")
    name: str
    shapes: list[Shape] = Field(default_factory=list)


class Said(BaseModel):
    who: str  # "owner" | "ai"
    text: str


def _rows(shapes: list[Shape]) -> list[str]:
    rows = []
    for s in shapes:
        row: dict[str, Any] = {"id": s.id, "kind": s.kind, "x": round(s.x), "y": round(s.y)}
        if s.w is not None and s.h is not None:
            row["w"], row["h"] = round(s.w), round(s.h)
        if s.text:
            row["text"] = s.text[:MAX_SPEC if s.text.startswith(actions.ARCH_PREFIX) else MAX_TEXT]
        if s.color:
            row["color"] = s.color
        if s.from_ or s.to:
            row["from"], row["to"] = s.from_, s.to
        if s.by == "ai":
            row["by"] = "ai"
        rows.append(json.dumps(row, ensure_ascii=False))
    return rows


def board_text(shapes: list[Shape], history: list[Said], words: str, page: str = "",
               pages: list[BoardPage] | None = None) -> str:
    """What the AI reads: the page the owner is on (the picture shows it), then every other page's shapes."""
    room = MAX_SHAPES
    listed = _rows(shapes[:room])
    more = f"\n(and {len(shapes) - room} more shapes not listed)" if len(shapes) > room else ""
    room -= len(listed)
    where = f' on page "{page}", the one the owner is looking at' if page else ""
    out = (f"Shapes{where} ({len(shapes)}):\n" + ("\n".join(listed) or "(this page is empty)") + more)
    for other in pages or []:
        rows = _rows(other.shapes[:max(room, 0)])
        room -= len(rows)
        cut = f"\n(and {len(other.shapes) - len(rows)} more shapes not listed)" if len(rows) < len(other.shapes) else ""
        out += (f'\n\nShapes on page "{other.name}" ({len(other.shapes)}):\n'
                + ("\n".join(rows) or "(this page is empty)") + cut)
    talk = "\n".join(f"{h.who}: {h.text[:500]}" for h in history[-MAX_HISTORY:])
    return (out + (f"\n\nEarlier in this session:\n{talk}" if talk else "")
            + f"\n\nThe owner says: {words.strip() or '(nothing; look at the board and help with what they drew)'}")


def page_ids(shapes: list[Shape], page: str, pages: list[BoardPage] | None) -> dict[str, set[str]]:
    """Each page's shape ids by page name, the owner's page included."""
    out = {p.name: {s.id for s in p.shapes} for p in pages or []}
    if page:
        out[page] = {s.id for s in shapes}
    return out


Ask = Callable[[providers.Call], Awaitable[str]]
FIX = ("Your answer could not be used: {error}. Answer again with only the JSON object described above, "
       "using only the listed actions and existing shape ids.")


SPEC_FIX = ("These diagrams from your answer could not be drawn; the reason follows each one:\n{bad}\n\n"
            "Answer with only the JSON object described above: \"say\" empty and \"actions\" holding the same "
            "{n} architecture action(s), each corrected, in this order.")


async def turn(ask: Ask, shapes: list[Shape], history: list[Said], words: str,
               image_b64: str | None, page: str = "", pages: list[BoardPage] | None = None) -> actions.Checked:
    """Ask once; if the answer is not usable JSON, ask once more with the error. Diagrams whose spec breaks the
    rules are sent back once to be corrected, and each correction takes its diagram's place (and page). Unknown ids
    are dropped."""
    text = board_text(shapes, history, words, page, pages)
    answer = await ask(providers.Call(SYSTEM, text, image_b64))
    try:
        reply = actions.parse_reply(answer)
    except ValueError as exc:
        answer = await ask(providers.Call(SYSTEM, f"{text}\n\n{FIX.format(error=exc)}", image_b64, strict=True))
        reply = actions.parse_reply(answer)
    known = {s.id for s in shapes}
    on_pages = page_ids(shapes, page, pages)
    checked = actions.check(reply, known, on_pages)
    bad = [r for r in checked.rejected if str(r["reason"]).startswith("spec:")]
    if not bad:
        return checked
    listed = "\n".join(f"{json.dumps(r['action'], ensure_ascii=False)}\nreason: {r['reason']}" for r in bad)
    try:
        fixed = actions.parse_reply(await ask(providers.Call(
            SYSTEM, f"{text}\n\n{SPEC_FIX.format(bad=listed, n=len(bad))}", None, strict=True))).actions
    except (ValueError, providers.ProviderError):
        return checked  # the first answer's good work still stands
    if len(fixed) != len(bad):
        return checked
    swap = {id(r["action"]): new for r, new in zip(bad, fixed, strict=True)}
    merged = [swap.get(id(a), a) for a in reply.actions]
    return actions.check(reply.model_copy(update={"actions": merged}), known, on_pages)


# ---- from board to project (ADR-0037 §6): the brief the owner edits and approves -------------------------------
BRIEF_SYSTEM = """You turn a whiteboard brainstorm into a project brief for a team of AI developers.
You see a picture of the board and a list of its shapes (screens are usually frames; arrows are flows).

Write the brief as these lines, in this order, and nothing else:
name: <a short product name>
repo: <a folder name: lowercase letters, numbers and dashes>
stack: <the platform and stack the board implies, or leave empty to let the team recommend one>
kind: software
users: <who will use it, from the board; leave empty if the board does not say>
summary: <one or two sentences: what it is and why>
details:
<everything the team needs, as plain sections:
Screens: one line per screen on the board, with its parts.
Flows: one line per arrow or step (from -> to: what triggers it).
Features: the features the board shows or implies.
Open questions: what the board leaves undecided.>

Describe only what is on the board or clearly implied by it; mark guesses as guesses. The team also receives the
board itself as docs/design/board.png, board.svg and board.tldr."""

BRIEF_FIX = "That brief could not be used: {error}. Write it again with exactly the lines described above."


def clean_brief(text: str) -> str:
    """The model's brief without code fences or words before `name:`."""
    raw = actions.FENCE.sub("", text.strip())
    start = raw.lower().find("name:")
    return raw[start:].strip() if start >= 0 else raw


async def brief(ask: Ask, shapes: list[Shape], history: list[Said], words: str, image_b64: str | None) -> str:
    """A `/project new` brief drafted from the board; one retry when it does not parse. Raises ValueError."""
    from law import projects

    text = board_text(shapes, history, words or "Draft the project brief for what is on this board.")
    draft = clean_brief(await ask(providers.Call(BRIEF_SYSTEM, text, image_b64)))
    try:
        projects.parse_template(draft)
    except projects.TemplateError as exc:
        draft = clean_brief(await ask(providers.Call(BRIEF_SYSTEM, f"{text}\n\n{BRIEF_FIX.format(error=exc)}",
                                                     image_b64)))
        try:
            projects.parse_template(draft)
        except projects.TemplateError as again:
            raise ValueError(str(again)) from again
    return draft
