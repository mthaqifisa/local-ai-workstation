"""What an architecture, flow, sequence or ER diagram says, as the agents write it (ADR-0038).

The agent names the parts and how they connect; it never places anything. LAW lays the diagram out (ELK) and draws it
in one house style, so every architecture diagram LAW makes, on the board or in a document, looks the same and reads
like an enterprise architecture figure: grouped tiers, icon tiles, technology lines and labelled flows.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, ValidationError, model_validator

Id = Annotated[str, Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_\-.]+$")]
Kind = Literal["user", "client", "web", "gateway", "service", "function", "database", "cache", "queue", "stream",
               "connector", "storage", "search", "ai", "security", "monitoring", "external", "network", "compute",
               "container", "scheduler", "analytics", "email", "payment", "ledger", "file"]
Tint = Literal["blue", "sky", "indigo", "violet", "purple", "pink", "red", "orange", "amber", "yellow", "green",
               "teal", "slate", "grey"]
Style = Literal["sync", "async", "data"]
Shape = Literal["start", "end", "step", "decision", "data"]
# Pictographs, emoji dingbats, flags and the emoji variation selector: never a diagram's icons (owner, 2026-12-15).
EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u26FF\u2705\u270A\u270B\u2728\u274C\u274E"
                   "\u2753-\u2755\u2757\u2795-\u2797\u27B0\u27BF\u2B1B\u2B1C\u2B50\u2B55\uFE0F]")
NO_EMOJI = ("has an emoji: a named product, company or app shows its own logo (icon: brand:<slug>), anything else "
            "its kind's icon or a Tabler icon; the words stay plain text")

MAX_NODES = 30  # more than this does not read on one page: split the system into views
MAX_EDGES = 60


MAX_COLUMNS = 16  # a table's rows on an ER diagram; show the ones that matter (keys first)
Key = Literal["PK", "FK", "UK", "PK FK"]


class Column(BaseModel):
    """One column of a table on an ER diagram: its name, its type and whether it is a key."""

    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=32)]
    type: Annotated[str, Field(max_length=24)] = ""
    key: Key | None = None


class Node(BaseModel):
    """One component: an icon tile, its name and the technology under it (an ER diagram: a table and its columns)."""

    model_config = ConfigDict(extra="forbid")
    id: Id
    label: Annotated[str, Field(min_length=1, max_length=40)]
    tech: Annotated[str, Field(max_length=48)] = ""
    kind: Kind = "service"
    icon: Annotated[str, Field(max_length=60)] | None = None
    color: Tint | None = None
    group: Id | None = None
    items: Annotated[list[Annotated[str, Field(min_length=1, max_length=24)]], Field(max_length=6)] = Field(
        default_factory=list)
    shape: Shape | None = None  # type: flow only; step when left out
    columns: Annotated[list[Column], Field(max_length=MAX_COLUMNS)] = Field(default_factory=list)  # type: erd only

    @property
    def form(self) -> Shape:
        """What a flow draws this node as."""
        return self.shape or "step"


class Group(BaseModel):
    """A tier, zone or bounded context: a titled panel around its nodes (and groups)."""

    model_config = ConfigDict(extra="forbid")
    id: Id
    label: Annotated[str, Field(min_length=1, max_length=48)]
    parent: Id | None = None


class Edge(BaseModel):
    """A flow between two nodes. sync: a request (solid), async: an event or message (dashed), data: replication or
    a data feed (dotted)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: Id = Field(alias="from")
    to: Id
    label: Annotated[str, Field(max_length=40)] = ""
    style: Style = "sync"
    both: bool = False
    card: Literal["1:1", "1:N", "N:1", "N:M"] | None = None  # type: erd only: how many rows on each end


MAX_BRANCHES = 3  # a decision's tips: ahead and the two sides
MAX_PARTICIPANTS = 8  # a sequence diagram wider than this does not read on a page: split the interaction
MAX_MESSAGES = 40
MAX_DEPTH = 2  # blocks inside blocks
Line = Annotated[str, Field(min_length=1, max_length=56)]


class Message(BaseModel):
    """One call or reply between two participants (a sequence diagram's arrow). sync: a request that waits (solid,
    filled head), async: fire and forget (solid, open head), reply: the answer going back (dashed). payload: what the
    message carries, one field a line ("amount: 25.00")."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: Id = Field(alias="from")
    to: Id
    label: Annotated[str, Field(min_length=1, max_length=60)]
    style: Literal["sync", "async", "reply"] = "sync"
    payload: Annotated[list[Line], Field(max_length=8)] = Field(default_factory=list)


class Note(BaseModel):
    """A note across one participant's lifeline, or spanning two."""

    model_config = ConfigDict(extra="forbid")
    note: Annotated[str, Field(min_length=1, max_length=140)]
    over: Annotated[list[Id], Field(min_length=1, max_length=2)]


class Branch(BaseModel):
    """An alt block's other case."""

    model_config = ConfigDict(extra="forbid")
    label: Annotated[str, Field(min_length=1, max_length=48)]
    steps: Annotated[list[Step], Field(min_length=1)]


class Block(BaseModel):
    """A frame around steps: alt (if/else), opt (only if), loop (repeats), par (at the same time)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    block: Literal["alt", "opt", "loop", "par"]
    label: Annotated[str, Field(min_length=1, max_length=48)]
    steps: Annotated[list[Step], Field(min_length=1)]
    else_: Annotated[list[Branch], Field(alias="else", max_length=3)] = Field(default_factory=list)


def _step_kind(v: Any) -> str | None:
    if isinstance(v, dict):
        return "block" if "block" in v else "note" if "note" in v else "message"
    if isinstance(v, BaseModel):
        return {"Message": "message", "Note": "note", "Block": "block"}.get(type(v).__name__)
    return None


Step = Annotated[Union[Annotated[Message, Tag("message")], Annotated[Note, Tag("note")],  # noqa: UP007
                       Annotated[Block, Tag("block")]], Discriminator(_step_kind)]
Branch.model_rebuild()
Block.model_rebuild()


def walk(steps: list[Step], depth: int = 0) -> list[tuple[Step, int]]:
    """Every step in reading order, with how many blocks it sits in."""
    out: list[tuple[Step, int]] = []
    for s in steps:
        out.append((s, depth))
        if isinstance(s, Block):
            out += walk(s.steps, depth + 1)
            for b in s.else_:
                out += walk(b.steps, depth + 1)
    return out


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["architecture", "flow", "sequence", "erd"] = "architecture"
    title: Annotated[str, Field(min_length=1, max_length=80)]
    subtitle: Annotated[str, Field(max_length=120)] = ""
    direction: Literal["right", "down"] = "right"
    groups: list[Group] = Field(default_factory=list, max_length=12)
    nodes: Annotated[list[Node], Field(min_length=1, max_length=MAX_NODES)]
    edges: list[Edge] = Field(default_factory=list, max_length=MAX_EDGES)
    legend: bool = True
    steps: list[Step] = Field(default_factory=list)  # type: sequence only: the messages, in order
    numbered: bool = True  # type: sequence: number the messages

    @model_validator(mode="after")
    def _references(self) -> Spec:
        ids = [n.id for n in self.nodes] + [g.id for g in self.groups]
        dup = sorted({i for i in ids if ids.count(i) > 1})
        if dup:
            raise ValueError(f"ids must be unique; repeated: {', '.join(dup)}")
        nodes = {n.id for n in self.nodes}
        groups = {g.id: g for g in self.groups}
        for n in self.nodes:
            if n.group is not None and n.group not in groups:
                raise ValueError(f"node {n.id}: no group {n.group}")
        for g in self.groups:
            seen = {g.id}
            parent = g.parent
            while parent is not None:
                if parent not in groups:
                    raise ValueError(f"group {g.id}: no parent group {parent}")
                if parent in seen:
                    raise ValueError(f"group {g.id}: groups form a loop")
                seen.add(parent)
                parent = groups[parent].parent
        for e in self.edges:
            for end in (e.from_, e.to):
                if end not in nodes:
                    hint = " (connect to a node inside the group)" if end in groups else ""
                    raise ValueError(f"edge {e.from_} -> {e.to}: no node {end}{hint}")
            if e.from_ == e.to:
                raise ValueError(f"edge {e.from_} -> {e.to}: a node cannot connect to itself")
        used = {n.group for n in self.nodes} | {g.parent for g in self.groups}
        empty = [g.id for g in self.groups if g.id not in used]
        if empty:
            raise ValueError(f"groups with nothing in them: {', '.join(empty)}")
        if self.type != "erd":
            tabled = [n.id for n in self.nodes if n.columns] + [f"{e.from_}->{e.to}" for e in self.edges if e.card]
            if tabled:
                raise ValueError(f"columns and card are for type: erd ({', '.join(tabled)})")
        if self.type == "flow":
            self._flow_rules()
        elif self.type == "sequence":
            self._sequence_rules()
        elif self.type == "erd":
            self._erd_rules()
        else:
            shaped = [n.id for n in self.nodes if n.shape is not None]
            if shaped:
                raise ValueError(f"shape is for type: flow ({', '.join(shaped)}); an architecture node has a kind")
        if self.steps and self.type != "sequence":
            raise ValueError("steps are for type: sequence; architecture and flow diagrams use edges")
        return self

    def _sequence_rules(self) -> None:
        """A sequence diagram: participants (nodes) across the top, steps down the page; no edges or groups."""
        if self.edges or self.groups:
            raise ValueError("a sequence diagram has steps (messages), not edges or groups")
        if not self.steps:
            raise ValueError("a sequence diagram needs steps: the messages between its participants, in order")
        if len(self.nodes) > MAX_PARTICIPANTS:
            raise ValueError(f"{len(self.nodes)} participants; at most {MAX_PARTICIPANTS}: split the interaction")
        odd = [n.id for n in self.nodes if n.shape is not None or n.items]
        if odd:
            raise ValueError(f"a participant has a kind (and tech), not shape or items: {', '.join(odd)}")
        nodes = {n.id for n in self.nodes}
        steps = walk(self.steps)
        for s, depth in steps:
            if depth > MAX_DEPTH:
                raise ValueError(f"blocks nest at most {MAX_DEPTH} deep: flatten one")
            if isinstance(s, Message):
                ends, what = [s.from_, s.to], s.label
            elif isinstance(s, Note):
                ends, what = s.over, s.note[:30]
            else:
                continue
            for end in ends:
                if end not in nodes:
                    raise ValueError(f"step {what!r}: no participant {end}")
        sent = sum(isinstance(s, Message) for s, _ in steps)
        if sent > MAX_MESSAGES:
            raise ValueError(f"{sent} messages; at most {MAX_MESSAGES}: split the interaction into diagrams")
        if not sent:
            raise ValueError("a sequence diagram needs at least one message")

    def _erd_rules(self) -> None:
        """An ER diagram: tables (nodes with columns) joined by relationships (edges with a card); no groups."""
        if self.groups:
            raise ValueError("an ER diagram has tables and relationships, not groups: one diagram per domain")
        bare = [n.id for n in self.nodes if not n.columns]
        if bare:
            raise ValueError(f"every table needs columns: {', '.join(bare)}")
        odd = [n.id for n in self.nodes if n.shape is not None or n.items or n.icon or n.tech]
        if odd:
            raise ValueError(f"a table has a label and columns, not shape, items, icon or tech: {', '.join(odd)}")
        loose = [f"{e.from_}->{e.to}" for e in self.edges if e.card is None]
        if loose:
            raise ValueError(f"every relationship needs card (1:1, 1:N, N:1 or N:M): {', '.join(loose)}")
        for n in self.nodes:
            names = [c.name for c in n.columns]
            twice = sorted({c for c in names if names.count(c) > 1})
            if twice:
                raise ValueError(f"table {n.id}: column names repeat: {', '.join(twice)}")

    def _flow_rules(self) -> None:
        """A flow's groups are its swimlanes: one level, and every step in one when there are any."""
        nested = [g.id for g in self.groups if g.parent]
        if nested:
            raise ValueError(f"a flow's groups are swimlanes and cannot nest: {', '.join(nested)}")
        if self.groups:
            loose = [n.id for n in self.nodes if n.group is None]
            if loose:
                raise ValueError(f"with swimlanes every step needs a group (its lane): {', '.join(loose)}")
        listed = [n.id for n in self.nodes if n.items]
        if listed:
            raise ValueError(f"items are for architecture nodes, not flow steps: {', '.join(listed)}")
        for n in self.nodes:
            out = sum(e.from_ == n.id for e in self.edges)
            if n.form == "decision" and out > MAX_BRANCHES:
                raise ValueError(f"decision {n.id} has {out} branches; at most {MAX_BRANCHES}: split it in two")
            if n.form == "end" and out:
                raise ValueError(f"{n.id} is an end: nothing leaves it")
            if n.form == "start" and any(e.to == n.id for e in self.edges):
                raise ValueError(f"{n.id} is a start: nothing comes into it")


def _emoji_at(data: Any, where: str = "") -> str | None:
    """Where the first emoji in a spec's text is (e.g. nodes.2.label), or None."""
    if isinstance(data, str):
        return where or "spec" if EMOJI.search(data) else None
    items = data.items() if isinstance(data, dict) else enumerate(data) if isinstance(data, list) else ()
    for key, value in items:
        found = _emoji_at(value, f"{where}.{key}" if where else str(key))
        if found:
            return found
    return None


def parse(data: Any) -> Spec:
    """A spec from parsed YAML/JSON; a ValueError says what is wrong in words an agent can act on."""
    emoji = _emoji_at(data)
    if emoji:
        raise ValueError(f"{emoji}: {NO_EMOJI}")
    try:
        return Spec.model_validate(data)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(p) for p in err["loc"])
        msg = err["msg"].removeprefix("Value error, ")
        raise ValueError(f"{where}: {msg}" if where else msg) from None


def load(path: Path) -> Spec:
    text = path.read_text(encoding="utf-8")
    data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    return parse(data)


GUIDE = """Architecture diagrams (law diagram): name the parts and the flows; LAW lays them out and draws them in its
house style (icon tiles, tier panels, labelled arrows). Never give coordinates. YAML or JSON:

title: Mobile Transaction & CDC Streaming      # what the figure shows
subtitle: Container view                        # optional (C4 level, environment, version)
direction: right                                # right (flows left to right, default) or down
groups:                                         # tiers, zones, bounded contexts; parent: nests one in another
  - {id: edge, label: User Interface}
  - {id: stream, label: Data Streaming & CDC}
nodes:                                          # up to 30; split a bigger system into views
  - {id: app, label: Mobile App, tech: iOS / Android, kind: client, group: edge}
  - {id: gw, label: Transaction API Gateway, tech: Kong, kind: gateway}
  - {id: tx, label: Transaction Service, tech: Go microservice, kind: service}
  - {id: db, label: Primary Database, tech: PostgreSQL 16, kind: database, icon: brand:postgresql}
  - {id: kafka, label: Apache Kafka, tech: 3-broker cluster, kind: stream, icon: brand:apachekafka,
     group: stream, items: [tx.events, ledger.cdc]}
edges:                                          # style: sync (request), async (event/message), data (replication)
  - {from: app, to: gw, label: JSON/REST}
  - {from: db, to: kafka, label: WAL (CDC), style: data}
  - {from: kafka, to: ledger, label: tx events, style: async}

kind sets the tile colour and default icon: user, client, web, gateway, service, function, database, cache, queue,
stream, connector, storage, search, ai, security, monitoring, external, network, compute, container, scheduler,
analytics, email, payment, ledger, file. icon: a Tabler icon name (e.g. server, cloud, lock, credit-card) or
brand:<simple-icons slug> for a product logo. A part that is a named product, company, app, card scheme or
platform with its own logo shows that logo (brand:applepay, brand:visa, brand:mastercard, brand:googlepay,
brand:apachekafka, brand:postgresql, brand:redis, brand:kubernetes); LAW also picks it when tech (or the label)
names one product it has a logo for. Simple Icons has no logo for some (AWS, Azure, OpenAI, most banks): use kind
and tech then. Never an emoji, in any text: a diagram with one is sent back.
color overrides the tint: blue, sky, indigo, violet, purple, pink, red, orange, amber, yellow, green, teal, slate,
grey.
Write for the reader: label = the component's name (Title Case, under 30 characters), tech = what it runs on,
edge label = what flows (protocol or message), 1-4 words. One idea per diagram: a context view and a container view
are two diagrams.

Flows (type: flow): process flow diagrams, flowcharts and swimlane diagrams, drawn in the same house style:

type: flow
title: Cashback on a QR Payment
direction: right                                # right, or down for a tall flowchart
groups:                                         # optional swimlanes: who does each step (one level)
  - {id: user, label: Customer}
  - {id: app, label: Wallet App}
nodes:                                          # shape: start, end, step (default), decision, data
  - {id: s, label: Scan merchant QR, shape: start, group: user}
  - {id: pay, label: Confirm with PIN, group: user}
  - {id: ok, label: "Fraud check passed?", shape: decision, group: app}  # quote a label with ? or :
  - {id: done, label: Cashback credited, shape: end, group: app}
  - {id: stop, label: Payment declined, shape: end, group: app}
edges:
  - {from: s, to: pay}
  - {from: pay, to: ok}
  - {from: ok, to: done, label: "Yes"}          # a decision's first branch goes straight on: list the main path first
  - {from: ok, to: stop, label: "No"}           # its others leave from its sides; at most 3 branches

Labels are short verb phrases (steps) or questions (decisions); tech: an optional second line (system or role).
Use groups as lanes only when who-does-what matters; then every step is in a lane. A flow has no kind, icon or items.

Sequence diagrams (type: sequence): who calls whom, in order, with what each request and response carries. The nodes
are the participants (left to right in the order given, with kind and tech as above); steps run down the page:

type: sequence
title: Pay with a Cashback Voucher
subtitle: Happy path, with the payload of each call
nodes:                                          # participants, up to 8: the caller first
  - {id: app, label: Wallet App, kind: client}
  - {id: pay, label: Payment Service, tech: Go, kind: service}
  - {id: cb, label: Cashback Engine, kind: service}
steps:
  - {from: app, to: pay, label: POST /payments, payload: ["amount: 25.00", "merchantId: M-1029", "voucherId: V-88"]}
  - {from: pay, to: cb, label: Apply voucher, payload: ["voucherId: V-88", "amount: 25.00"]}
  - {from: cb, to: pay, label: 200 OK, style: reply, payload: ["cashback: 2.50", "status: APPLIED"]}
  - block: alt                                  # alt (if/else), opt (only if), loop, par
    label: Voucher valid
    steps:
      - {from: pay, to: app, label: 201 Created, style: reply, payload: ["paymentId: P-551", "cashback: 2.50"]}
    else:
      - label: Voucher expired
        steps:
          - {from: pay, to: app, label: 409 Conflict, style: reply, payload: ["error: VOUCHER_EXPIRED"]}
  - {note: Cashback is credited after the payment settles, over: [pay, cb]}

style: sync (a call that waits, the default), async (an event or message: fire and forget), reply (the response,
dashed). label: the operation (POST /payments, publish payment.settled, 200 OK), under 60 characters. payload: the
fields that matter, one per line, "name: example value", up to 8 lines; leave it out when nothing is carried. A
message to the same participant is a self call. Up to 40 messages; one scenario per diagram.
ER diagrams (type: erd): the tables of a database and how they relate. Nodes are tables, each with its columns
(the keys and the columns that matter, up to 16); edges are relationships with card (rows on the from side : rows on
the to side) and a short label:

type: erd
title: Cashback Ledger Schema
subtitle: PostgreSQL 16
nodes:
  - id: users
    label: users
    columns: [{name: user_id, type: uuid, key: PK}, {name: phone, type: varchar(15), key: UK},
              {name: kyc_level, type: smallint}, {name: created_at, type: timestamptz}]
  - id: txns
    label: transactions
    columns: [{name: txn_id, type: uuid, key: PK}, {name: user_id, type: uuid, key: FK},
              {name: amount, type: "numeric(12,2)"}, {name: status, type: varchar(16)}]
  - id: cashback
    label: cashback_credits
    columns: [{name: credit_id, type: uuid, key: PK}, {name: txn_id, type: uuid, key: FK},
              {name: amount, type: "numeric(12,2)"}, {name: version, type: int}]
edges:
  - {from: users, to: txns, card: "1:N", label: makes}
  - {from: txns, to: cashback, card: "1:1", label: earns}

key: PK, FK, UK or "PK FK". card: 1:1, 1:N, N:1 or N:M; LAW draws crow's feet on the many side. An ER diagram has
no groups, kinds or icons; one diagram per domain."""
