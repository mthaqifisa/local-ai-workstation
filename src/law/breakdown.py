"""A book's chapter tickets broken into section tickets, one milestone at a time, before its first session.

The planner writes the whole book's tickets in one answer, and that answer has a token cap: for a long book it
gives one ticket per chapter (2026-12-12: the Digital Bank book's 31 chapters in 49 tickets, its data chapter's
eleven sub-chapters in two, where the chapter 7 trial needed 29 tickets for three sections). A session given a
whole chapter writes it thin. So when a milestone starts, LAW asks for each of its open tickets' sub-tickets
(BADB-17 -> BADB-17.1, BADB-17.2 ...), with the brief at hand. The parent keeps its line and any
`[sends chapters/...]` tag: LAW ticks it once all its parts are ticked (tasks.tick_split_parents), and that sends the
chapter.
"""

from __future__ import annotations

import re
from pathlib import Path

from law.book_pdf import SENDS_TAG

LOG = ".law/broken-down.txt"  # tickets already asked about (split or kept), one ID per line
MAX_PARTS = 40
ID = r"[A-Z][A-Z0-9]*-\d+"
TOP_OPEN = re.compile(rf"^- \[ \]\s*({ID})\b(.*)$")  # an unticked top-level ticket without a part number
HEAD = re.compile(r"^ {0,3}#{3,}\s+(.+?)\s*$")
PART = re.compile(rf"^\s*[-*]\s*\[ \]\s*({ID})\.\d+\b\s*(.+?)\s*$")

PROMPT = """Break one ticket of a book project into smaller tickets for the project board.

The ticket, in milestone "{milestone}":
{ticket}

The milestone's other tickets (each covers its own part: never repeat their work):
{others}

Reply with Markdown only. Either the single word KEEP, when the ticket is already one focused piece of work an AI
agent finishes in about two hours (a cover, the front matter), or its sub-tickets, one per line, numbered
{tid}.1, {tid}.2, ... in the order they are done:
"- [ ] {tid}.1 Title (acceptance: what proves it is done) [est 1.5h]"

Rules for the sub-tickets:
- Each is one focused piece: one `##` section of a chapter (or one part of a long section), one diagram, or one
  code feature; at most about two hours of agent work. [est ...] is your honest estimate.
- Together they cover everything the brief and the owner's request ask of this ticket's part of the book (its
  chapter or chapters, or the sections it names: a section number is the brief's section with that number), every
  sub-chapter and every topic named there, in their order, at the depth asked: none is merged away or left out.
- Research comes first: one research sub-ticket per chapter (every fact recorded with its source and quote in
  .law/RESEARCH.md, every part of each key regulation, standard or specification gone through rather than a
  selection, and the sources' figures worth showing saved with their reuse terms) before the writing sub-tickets
  that use it. A ticket that researches several chapters becomes
  one research sub-ticket per chapter.
- Every diagram the brief asks for gets its own sub-ticket, named by its file (diagrams/<name>.arch.yaml or .mmd):
  a sequence diagram for each journey or flow described, an ER diagram for each database or set of tables named,
  architecture, deployment and state diagrams.
- Working code the chapter quotes gets its own sub-tickets tagged [role coder], each one service feature with its
  tests, before the text that quotes it.
- A chapter's last sub-ticket writes its failure modes and its recipe. No sub-ticket carries a [sends ...] tag:
  the ticket above keeps it.
- Each acceptance ends with "bash .law/check.sh exits 0".
{conventions}
THE BRIEF AND THE OWNER'S REQUEST:
{request}"""


def milestone_of(plan: str, ticket_id: str) -> str:
    """The heading of the milestone a ticket is in ("" when none)."""
    milestone = ""
    for line in plan.splitlines():
        if head := HEAD.match(line):
            milestone = head.group(1)
        elif (m := TOP_OPEN.match(line)) and m.group(1) == ticket_id:
            return milestone
    return ""


def due(plan: str, milestone: str, asked: set[str]) -> list[tuple[str, str]]:
    """The open top-level tickets of `milestone` with no parts yet and not asked about: (ID, ticket line)."""
    current, found = "", []
    for line in plan.splitlines():
        if head := HEAD.match(line):
            current = head.group(1)
        elif current == milestone and (m := TOP_OPEN.match(line)) and m.group(1) not in asked \
                and not re.search(rf"\b{re.escape(m.group(1))}\.\d", plan):
            found.append((m.group(1), f"{m.group(1)}{m.group(2)}".strip()))
    return found


def siblings(plan: str, milestone: str, ticket_id: str) -> str:
    """The other ticket lines of a milestone, one per line ("(none)" when it has no others)."""
    current, found = "", []
    for line in plan.splitlines():
        if head := HEAD.match(line):
            current = head.group(1)
        elif current == milestone and (m := re.match(rf"^- \[[ xX]\]\s*({ID})\b(.*)$", line)) \
                and m.group(1) != ticket_id:
            found.append(f"- {m.group(1)}{m.group(2)}")
    return "\n".join(found) or "(none)"


def parts(reply: str, ticket_id: str) -> list[str]:
    """The sub-ticket lines of a reply, renumbered in order and without [sends] tags; [] for KEEP or no parts."""
    titles = [m.group(2) for line in reply.splitlines() if (m := PART.match(line)) and m.group(1) == ticket_id]
    if len(titles) < 2:
        return []
    return [f"  - [ ] {ticket_id}.{n} {SENDS_TAG.sub('', title).strip()}"
            for n, title in enumerate(titles[:MAX_PARTS], start=1)]


def insert(plan_file: Path, ticket_id: str, lines: list[str]) -> bool:
    """Put the parts under their ticket's line in .law/PLAN.md; False when the ticket is not there (still open)."""
    text = plan_file.read_text()
    out, done = [], False
    for line in text.splitlines(keepends=True):
        out.append(line)
        if not done and (m := TOP_OPEN.match(line.rstrip("\n"))) and m.group(1) == ticket_id:
            out.append("".join(f"{part}\n" for part in lines) if line.endswith("\n")
                       else "".join(f"\n{part}" for part in lines))
            done = True
    if done:
        plan_file.write_text("".join(out))
    return done


def asked(folder: Path) -> set[str]:
    log = folder / LOG
    return set(log.read_text().split()) if log.is_file() else set()


def record(folder: Path, ticket_id: str) -> None:
    log = folder / LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as fh:
        fh.write(ticket_id + "\n")
