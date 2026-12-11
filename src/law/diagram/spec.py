"""What an architecture diagram says, as the agents write it (ADR-0038).

The agent names the parts and how they connect; it never places anything. LAW lays the diagram out (ELK) and draws it
in one house style, so every architecture diagram LAW makes, on the board or in a document, looks the same and reads
like an enterprise architecture figure: grouped tiers, icon tiles, technology lines and labelled flows.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Id = Annotated[str, Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_\-.]+$")]
Kind = Literal["user", "client", "web", "gateway", "service", "function", "database", "cache", "queue", "stream",
               "connector", "storage", "search", "ai", "security", "monitoring", "external", "network", "compute",
               "container", "scheduler", "analytics", "email", "payment", "ledger", "file"]
Tint = Literal["blue", "sky", "indigo", "violet", "purple", "pink", "red", "orange", "amber", "yellow", "green",
               "teal", "slate", "grey"]
Style = Literal["sync", "async", "data"]
Shape = Literal["start", "end", "step", "decision", "data"]

MAX_NODES = 30  # more than this does not read on one page: split the system into views
MAX_EDGES = 60


class Node(BaseModel):
    """One component: an icon tile, its name and the technology under it."""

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


MAX_BRANCHES = 3  # a decision's tips: ahead and the two sides


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["architecture", "flow"] = "architecture"
    title: Annotated[str, Field(min_length=1, max_length=80)]
    subtitle: Annotated[str, Field(max_length=120)] = ""
    direction: Literal["right", "down"] = "right"
    groups: list[Group] = Field(default_factory=list, max_length=12)
    nodes: Annotated[list[Node], Field(min_length=1, max_length=MAX_NODES)]
    edges: list[Edge] = Field(default_factory=list, max_length=MAX_EDGES)
    legend: bool = True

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
        if self.type == "flow":
            self._flow_rules()
        else:
            shaped = [n.id for n in self.nodes if n.shape is not None]
            if shaped:
                raise ValueError(f"shape is for type: flow ({', '.join(shaped)}); an architecture node has a kind")
        return self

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


def parse(data: Any) -> Spec:
    """A spec from parsed YAML/JSON; a ValueError says what is wrong in words an agent can act on."""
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
brand:<simple-icons slug> for a product logo (brand:apachekafka, brand:postgresql, brand:redis, brand:kubernetes,
brand:nginx, brand:rabbitmq; AWS, Azure and OpenAI logos are not in the set: use kind and tech instead).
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
Mermaid stays for sequence, state and ER diagrams."""
