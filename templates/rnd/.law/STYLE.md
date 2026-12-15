# Style (LAW book kit)

Build and checks: `bash tools/build.sh` makes book.pdf and book.html from book.md and chapters/*.md; `bash .law/check.sh` builds
and runs tools/verify.py. Both are tested: write the book, do not rebuild the tooling. Change tools/ only when a
check is wrong, and say why in .law/PROGRESS.md.

- One source: book.md holds the metadata (and a preface, if any); each chapter is its own file in chapters/, named
  so they sort in order (`01-what-a-digital-bank-is.md`), starting with its `#` heading; sections are `##`.
  Never keep a second text. Footnote labels are shared by all chapters: prefix them (`[^ch1-bnm-dbf]`).
- Tickets: each chapter's last ticket (its recipe or closing ticket) ends with `[sends chapters/<file>.md]`, the
  chapter's own file. When LAW ticks it and the build passes, Tony sends the owner that chapter as a PDF. One such
  ticket per chapter, on the ticket that completes it, never on a research or cross-check ticket.
- Metadata in book.md's front matter: title, subtitle, date, edition, author, cover-image (a file in assets/).
- Citations: a footnote after the claim, `[^ch1-bnm-dbf]`, defined once in that chapter as
  `[^ch1-bnm-dbf]: Bank Negara Malaysia, *Licensing Framework for Digital Banks*, 31 Dec 2020, §5.2. https://...`
  (who, title, date or version, the clause, a link the reader can open). verify.py fails a footnote without a link.
- Facts come from .law/RESEARCH.md, where each one is recorded with its source, its saved copy in sources/ (not
  committed) and the exact quote or figure before it is written into the book. A fact that cannot be verified is
  not written. Search (`law search`) before calling a fact unknown, and never write about "the sources we hold":
  the reader cares what is published and by whom, not what this project downloaded.
- Each fact is stated once, where it belongs; later sections refer back to its explanation instead of
  restating it (a short fact is repeated in place: see Depth below).
- Architecture diagrams (a system's parts and how they connect: context, container, deployment, data flow):
  diagrams/<name>.arch.yaml in the spec `law diagram guide` prints. Name the parts and the flows; LAW lays them
  out and draws them to an enterprise standard. Never draw an architecture with Mermaid or Graphviz boxes. For a
  book page keep one to about 8 parts in a view (or direction: down): wider diagrams fail the readability check.
- Process flows, flowcharts and swimlane diagrams: the same .arch.yaml with type: flow (start, step, decision, end;
  groups are swimlanes). Never draw one with Mermaid or Graphviz boxes.
- Sequence diagrams (who calls whom, in order, with the payload each call and reply carries): the same .arch.yaml
  with type: sequence. For a book page keep a diagram to about 4 participants and 5 messages; split a longer
  interaction into parts (request, then callback), never shrink it.
- Wherever the book names a database, its tables or stored records: an entity-relationship diagram of them,
  diagrams/<name>.mmd with a Mermaid erDiagram (entities, key fields with types, relationships with cardinality).
- Other diagrams: diagrams/<name>.mmd (Mermaid) or .dot (Graphviz); build.sh renders them all. In the chapter:
  `![Figure caption that says what it shows](diagrams/<name>.png){#fig:<name>}`, referenced from the text as
  `@fig:<name>` (plain text, no backticks): LAW numbers it "Figure N" in both the PDF and the HTML. Never use raw
  Typst or HTML: it shows in one format only.
  verify.py fails a diagram whose text would be under 7 pt at page width or that is taller than a page:
  split it into parts (or lay it out top-to-bottom), never shrink it.
- In a diagram, a part that is a named product, company, app, card scheme or platform shows its own logo
  (icon: brand:<slug>, see `law diagram guide`); anything else its kind's icon. Never an emoji in a diagram:
  `law diagram` and verify.py send one back.
- Tables: Markdown pipe tables with a header row; keep them under about 6 columns so they fit A4.
- Code: fenced blocks with the language; lines at most 92 characters (verify.py checks).
- When book.md names a `code-repo:`, the code lives there and the text quotes it: a listing is
  ```{.go include="services/<name>/<file>" region="<name>"}``` (or `lines="10-40"`, or no range for the whole file)
  with an empty body; LAW fills it in and names the file. Mark a region in the code with comment lines
  `region: <name>` and `endregion: <name>`. A code listing over 15 lines that is not an include fails the check.
- Images (cover art, photos): assets/<name>.png, with a caption.

## Readers and voice

<!-- readers: LAW replaces this list with the approved plan's **Readers** when the build starts -->
The readers this document is written for, and what each needs. Until the plan names them, these:
- a decision-maker, who reads the opening and the summaries and must know what is decided and why;
- a domain expert, who checks that the subject matter is right and stated precisely;
- a scholar, who checks every claim against its source and every term against its definition;
- a practitioner, who wants the decisions, the trade-offs and steps a team can follow;
- a newcomer to the field, who must be able to follow every step.

Write so every one of them is served at once:
- Each `##` section opens with an **In short** paragraph of two or three sentences: what the section decides or
  shows, and why it matters to the reader. Then the plain explanation with an everyday picture, then the technical depth, then
  the failure modes and the recipe.
- One idea per sentence. Sentences average under 20 words and never pass 40 (verify.py checks). Paragraphs of
  three to five sentences. Active voice: say who does what ("the ledger rejects the entry", not "the entry is
  rejected").
- Define every term, product and acronym where the reader first meets it in the book, in plain words: what it is
  and why it comes up here (search the book first; if it is defined earlier, point there).
- Dashes are rare (verify.py allows 8 per 1,000 words): use full stops, commas or brackets.
- Quote a source only for its key phrase (at most 30 words); paraphrase the rest and keep the footnote.
- Prefer a small table or a figure to a long paragraph of comparisons, numbers or steps.
- Each fact once. Do not restate what an earlier section said; refer back to it ("see 7.1").
- Numbers carry their unit and their meaning: "RM 100.00 available", not "100.00".
- Headings name the idea in plain words, numbered the way the book numbers them ("7.1 Double-entry design");
  the kit switches automatic numbering off when you number them yourself.
- A Mermaid sequence diagram (prefer type: sequence above): short participant names (under 20 characters), labels
  under 60 characters, and a step a participant does on its own is a `Note right of <who>: ...`, never a message
  to itself (its label covers the line). verify.py checks these.
- Before you finish a section, run `python3 tools/verify.py --all` and read what it says about your section.

## Depth

Unless the plan sets a length, there is none: explain, never summarise. A section is done when a reader new to the
field could act on it without opening its sources, not when every topic in the ticket has been named.
- For each topic: what it is, why it matters to the reader, how it works step by step, and a worked example with
  real numbers (computed with python, each input cited). A rule or standard: each requirement that binds the work,
  what it means in practice, and how the design meets it.
- Cover each key source in full: go through every part of a regulation, standard or specification that bears on the
  section, not a selection. RESEARCH.md lists the parts covered and the parts judged out of scope, with the reason.
- A short fact the reader needs here (a limit, a figure, a one-line definition) is repeated in place with its
  footnote; refer back ("see 7.1") only for a longer explanation. "Each fact once" means no repeated explanations,
  not a reader sent elsewhere for a number.
- No padding either: no point made twice, no generic sentences that would fit any book.

## Figures from sources

When a source has a figure that helps the reader (a process or architecture diagram, a requirements table, a screen,
a chart), the book shows it.
- Research saves the image in sources/images/ and records it in RESEARCH.md: the source, the page, and the source's
  reuse terms (its licence or the sentence of its terms of use that allows or forbids reproduction).
- Reuse allowed (an open licence, public domain, or terms that permit reproduction with acknowledgement): copy it to
  assets/sources/<name>.png and show it as a figure whose caption ends with `Source: <who>, <title>.`, plus a
  footnote with the link. verify.py fails an image in assets/sources/ whose caption has no `Source:`.
- Not allowed or unclear: redraw it as the book's own diagram (diagrams/, as above) from the facts, captioned
  `Adapted from <who>, <title>.` with the footnote. Never copy logos or brand marks.
