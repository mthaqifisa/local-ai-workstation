# ADR-0038: Architecture diagrams to an enterprise standard (law diagram)

Date: 2026-12-11. Status: accepted (owner request, 2026-12-11).

## Context

The owner asked that every architecture diagram LAW makes (on the Draw tab, in documents, R&D, books and proposals)
reach the level of a reference figure they supplied: titled, grouped into tiers, each component an icon tile with
its name and technology, flows as labelled right-angled arrows. LAW drew architecture with Mermaid (C4 or
flowcharts) or Graphviz in documents and with loose boxes on the board, which read as sketches.

RESEARCH.md picks Mermaid/Graphviz for diagrams. This ADR changes that for architecture diagrams only; Mermaid stays
for state diagrams (flows, sequence diagrams and, on the Draw tab, ER diagrams moved to law diagram too: see below), and Graphviz for anything an agent already writes in DOT.

## Decision

Agents describe an architecture; LAW draws it. An agent writes a small spec (`law diagram guide`): title, groups
(nestable), nodes (name, technology, kind, optional icon, colour and list items) and edges (label; sync, async or
data; one- or two-way). It never gives coordinates: models place shapes poorly, and the board turn that dropped
screens on top of each other (2026-12-11) showed it.

    spec -> ELK layered layout (elkjs, in Node) -> SVG in one house style -> PNG (headless Chromium)

- **Layout: ELK** (Eclipse Layout Kernel, elkjs 0.12.2, EPL-2.0), the engine Mermaid and D2 use for this. Compound
  nodes (groups), fixed ports at each tile so arrows meet the icon, orthogonal routing, model order kept (agents list
  parts in flow order). A flow longer than 2.4:1 is also laid out flat with ELK's graph wrapping (each grouped node
  keeps room for its panel; ELK will not wrap a graph whose edges carry labels, so LAW places those chips after);
  the wrapped layout is used only when it passes every check and is squarer. Routes are squared up and an inner
  stretch is centred in the free band it crosses, so no flow hugs a panel.
- **Style: LAW's own SVG** (law.diagram.draw): centred title and subtitle, soft tier panels, gradient icon tiles
  with a white icon, name in bold and technology under it, optional pills (topics, queues), rounded orthogonal
  flows with arrowheads (solid request, dashed event, dotted data), label chips, and a legend when styles differ.
- **Icons:** Tabler icons (MIT, @tabler/icons 3.57.0) for kinds of component and Simple Icons (CC0, 16.40.0) for
  product logos (`brand:apachekafka`). Both are read from disk and inlined; a diagram loads nothing from the network.
- **Install:** `law install --only diagram-tools` (part of `./install.sh`) puts the three pinned packages in
  ~/LAW/runtime/diagram. Node comes with the Brew step.

Considered: **D2** (MPL-2.0) lays out well but a node's name and a second, smaller technology line, the tile look
and per-flow label chips need custom styling per diagram; **Graphviz** HTML labels can, but its orthogonal routing
does not place edge labels; **Mermaid architecture-beta** has few layout controls. ELK plus a house renderer keeps
the look identical everywhere and the code that is LAW's own to glue: sizing, drawing, checks and the judge (about 1,200 lines).

## Flows (added 2026-12-11)

The first board test (a TnG cashback flow) drew its process flow and flowchart from loose board shapes: lane names
off their bands, clipped text, diagonal arrows and four "No" branches crossing into one end. Flows now use the same
pipeline with `type: flow`:

- **Shapes:** start and end pills, step boxes, decision diamonds and data parallelograms, sized from their text (a
  diamond is twice its text block, so the text clears its sides). No icons, kinds or pills.
- **Decisions:** arrows come in at one tip; the first branch leaves from the tip straight ahead, the others from the
  side tips, each on the side its target lies (at most three branches). Yes / No sit by the decision.
- **Swimlanes:** a flow's groups are lanes (one level; every step in one). A first ELK pass orders the steps; LAW
  then sets each step in its lane's band (a track per step that would overlap another in the same lane) and ELK lays
  it out again keeping those places (its INTERACTIVE layering, crossing and placement strategies). LAW places the
  labels (ELK's interactive mode puts label dummies at the top), turns a detour into an L where the L is clear, and
  draws the lanes edge to edge round the result, the line between two lanes where no flow runs along it.
- **Checks:** as for architecture, except that flows crossing lanes and lane names are expected; a flow along a lane
  line is still a problem.

## Sequence diagrams (added 2026-12-11)

The owner asked for sequence diagrams that show each call's request and response payload on the arrows going back
and forth. Mermaid draws sequence diagrams but not payloads, and not in the house style, so they are a third type:

- **Spec:** `type: sequence`; the nodes are the participants (kind, tech and icon as in an architecture), and
  `steps` lists, in order, messages (`from`, `to`, `label`, `style`: sync, async or reply, and `payload`: up to 8
  lines), notes over one or two participants, and alt, opt, loop and par blocks (alt with `else` cases), nested at
  most two deep. Up to 8 participants and 40 messages.
- **Layout:** no engine is needed, so LAW builds it in Python (`law.diagram.sequence`): each participant is a
  column; the gap between two columns is the widest label or payload card of any message between them, so nothing
  is squeezed. Rows run down the page; each message is numbered, its label and a monospace payload card sit at the
  sender's end of the arrow (they read with the call and stay clear of the lifelines a long arrow passes), and a
  block's frame is sized round everything inside it.
- **Look:** the participants are the same icon tiles; a call is a solid arrow with a filled head, an async message
  an open head, a reply a dashed line; the payload card's accent says which. A legend explains the styles used.
- **Checks:** every text is measured in the browser as for the other types; a diagram wider than 1700 px is a
  problem (fewer participants, shorter lines, or split). In books the A4 readability check applies as to any
  diagram, so a book keeps a sequence diagram to about 4 participants and 5 messages and splits a longer one.

## Quality gate (never self-graded)

1. **Deterministic checks** on every render (law.diagram.check): no overlapping parts; parts inside their group and
   off other groups; no flow through a part, over a panel neither end is in, across a panel's title or along its
   edge; no slanted segment; label chips off parts, panels and each other; at most 3600 x 2600 px and 4:1. The PNG
   step measures every text in the browser against its space. A problem is a sentence the agent acts on.
2. **Independent judge:** the `diagram_reviewer` role scores the PNG and its spec on flow, layout, labels,
   grouping, finish and fidelity (1-5; pass = every criterion >= 4), through the job queue. It runs on Inkling 2
   Mini (doc_judge): a vision model of another family than the Qwen writers; the judge role's Gemma build cannot
   see images.
3. **Eval:** `law diagram eval` renders, checks and judges evals/diagrams/*.arch.yaml (the owner's CDC reference,
   a nested three-tier deployment top to bottom, an event fan-out with a two-way call, a RAG system, Kubernetes
   namespaces two levels deep, a five-lane payment flow and a cashback decision flowchart) and writes results.json and report.md from the raw results. The render half runs in
   tests/integration/test_diagram_render.py.

## Where it is used

- **Draw tab:** an `architecture` action (the spec, architecture or flow; optional x/y and `replace`). LAW draws it to a picture named
  `architecture: <spec JSON>`; the AI sees that spec whole and redraws with `replace`, in the old one's place. A
  new diagram goes into empty space (actions.clear_of).
- **Proposals:** ```` ```{.architecture caption="..."} ```` blocks hold the spec; the check stage draws them, and a
  spec error or a check problem goes through the same repair loop as Mermaid, then to the review.
- **R&D and books:** diagrams/<name>.arch.yaml, built by tools/build.sh, sized by tools/prepare.py and checked for
  readability at A4 by tools/verify.py like any other figure (its smallest text, 8.6 pt at natural size, stays at
  7 pt or more only up to about 770 px wide: wider views are split or drawn top to bottom).
- **Documents and the architect role:** `law diagram render <spec>`; roles.yaml tells the architect and writer.

## ER diagrams (added 2026-12-17)

The Draw tab cannot show Mermaid, so an ERD asked for on the board came out as Mermaid text in a text box, or as a
flow of table names with no columns. ER diagrams are a fourth type, `type: erd`:

- **Spec:** nodes are tables with `columns` (name, type, and key: PK, FK, UK or "PK FK"; up to 16), edges are
  relationships with `card` (1:1, 1:N, N:1, N:M) and a short verb label. No groups, kinds or icons.
- **Layout:** ELK places the table cards (sized from their rows) and routes the relationships at right angles.
- **Drawing (`law.diagram.erd`):** a card per table with a tinted header and one row a column (key badges, name,
  type in monospace); crow's-foot notation at each end (two bars for one, a fork and a bar for many); the verb on a
  chip; a legend for the notation and the badges.

## Consequences

- One look for every architecture figure and process flow LAW makes, editable as text, diffable in git.
- Mermaid no longer draws flowcharts or sequence diagrams; it keeps state and screen-navigation diagrams, and the
  agents' documents keep Mermaid erDiagram until their instructions move to `type: erd` (the Draw tab uses it now).
- New host dependencies (three npm packages, ~25 MB) pinned in the installer.
- Text widths are estimated from Helvetica metrics for layout; the browser measurement catches a miss.
- A wide view does not fit a book page at a readable size: the agent is told to split it.
