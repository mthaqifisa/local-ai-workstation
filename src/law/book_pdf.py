"""Cut a built book.pdf into its chapters, for sending: one chapter as it is finished, or the whole book in volumes
when it is too big for one upload or email.

The book kit (templates/rnd) starts each chapter file with its `#` heading, and its Typst template starts every
level-1 heading on a new page, so a chapter is the pages from its heading's page to the page before the next
chapter's. Pandoc names each heading's PDF destination after the heading (its identifier rules below), and Poppler's
`pdfinfo -dests` lists those destinations with their pages. Poppler (pdfinfo, pdfseparate, pdfunite) is part of the
install, which the book kit's build already uses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError

# The tag on a book's ticket that finishes a chapter: when LAW ticks it, the chapter is sent to the owner.
SENDS_TAG = re.compile(r"\[sends (chapters/[\w.-]+\.md)\]", re.IGNORECASE)
HEADING_1 = re.compile(r"^#[ \t]+(?P<text>.+?)[ \t]*$")
EXPLICIT_ID = re.compile(r"\{[^}]*#([\w:.-]+)[^}]*\}\s*$")
ATTRS = re.compile(r"\s*\{[^}]*\}\s*$")


class BookPdfError(RuntimeError):
    pass


@dataclass(frozen=True)
class Chapter:
    file: str  # chapters/07-core-ledger.md
    title: str  # 7. The Core Ledger
    first: int  # its first page in book.pdf (1-based)
    last: int  # its last page


def plain(heading: str) -> str:
    """A heading's text as the reader sees it: no attributes, footnotes, link targets or emphasis marks."""
    text = ATTRS.sub("", heading)
    text = re.sub(r"\[\^[^\]]+\]", "", text)  # footnotes
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links and images keep their text
    text = re.sub(r"[*_`~]+(?=\S)|(?<=\S)[*_`~]+", "", text)  # emphasis and code marks
    return re.sub(r"\s+", " ", text).strip()


def identifier(heading: str) -> str:
    """Pandoc's automatic identifier for a heading (its `auto_identifiers` rules): an explicit `{#id}` wins;
    otherwise formatting is dropped, every character but letters, digits, `_`, `-` and `.` is removed, spaces become
    hyphens, letters are lowercased and everything before the first letter goes."""
    if explicit := EXPLICIT_ID.search(heading):
        return explicit.group(1)
    text = plain(heading)
    kept = "".join(c for c in text if c.isalnum() or c in "_-. \n").strip()
    slug = re.sub(r"\s+", "-", kept).lower()
    start = next((i for i, c in enumerate(slug) if c.isalpha()), len(slug))
    return slug[start:] or "section"


def chapter_heading(md: Path) -> tuple[str, str] | None:
    """(title, identifier) of a chapter file's `#` heading, outside code blocks; None when it has none."""
    fence = False
    for line in md.read_text(errors="replace").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
        elif not fence and (m := HEADING_1.match(line)):
            return plain(m.group("text")), identifier(m.group("text"))
    return None


def _reader(pdf: Path) -> PdfReader:
    try:
        return PdfReader(pdf)
    except (OSError, PyPdfError) as exc:
        raise BookPdfError(f"could not read {pdf.name}: {exc}") from exc


def destinations(reader: PdfReader) -> dict[str, int]:
    """Each named destination in the PDF and its page (1-based)."""
    pages: dict[str, int] = {}
    for name, dest in reader.named_destinations.items():
        try:
            page = reader.get_destination_page_number(dest)
        except (PyPdfError, ValueError, KeyError, AttributeError):
            continue
        if page is not None and page >= 0:
            pages[str(name)] = page + 1
    return pages


def chapters(folder: Path, pdf: Path | None = None) -> list[Chapter]:
    """The book's chapters in order with their pages in book.pdf (a chapter whose heading is not found is left
    out)."""
    reader = _reader(pdf or folder / "book.pdf")
    dests, total = destinations(reader), len(reader.pages)
    found: list[tuple[str, str, int]] = []
    for md in sorted((folder / "chapters").glob("*.md")):
        head = chapter_heading(md)
        if head and head[1] in dests:
            found.append((str(md.relative_to(folder)), head[0], dests[head[1]]))
    found.sort(key=lambda c: c[2])
    out: list[Chapter] = []
    for i, (file, title, first) in enumerate(found):
        last = found[i + 1][2] - 1 if i + 1 < len(found) else total
        out.append(Chapter(file, title, first, max(first, last)))
    return out


def cut(pdf: Path, first: int, last: int, out: Path) -> Path:
    """Pages first..last (1-based) of the PDF as their own file, shared fonts and images written once."""
    reader = _reader(pdf)
    if not 1 <= first <= last <= len(reader.pages):
        raise BookPdfError(f"no pages {first}-{last} in {pdf.name} ({len(reader.pages)} pages)")
    writer = PdfWriter()
    for n in range(first - 1, last):
        writer.add_page(reader.pages[n])
    writer.compress_identical_objects()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as fh:
        writer.write(fh)
    return out


def chapter_pdf(folder: Path, file: str, out_dir: Path) -> tuple[Chapter, Path]:
    """The chapter `file` (chapters/<name>.md) cut out of the built book.pdf, as <out_dir>/<name>.pdf."""
    match = next((c for c in chapters(folder) if c.file == file), None)
    if match is None:
        raise BookPdfError(f"{file} has no `#` heading in book.pdf (is it built?)")
    out_dir.mkdir(parents=True, exist_ok=True)
    return match, cut(folder / "book.pdf", match.first, match.last, out_dir / f"{Path(file).stem}.pdf")


def volumes(folder: Path, limit: int, out_dir: Path, pdf: Path | None = None) -> list[Path]:
    """book.pdf as it is when it is under `limit` bytes; otherwise cut at chapter boundaries into volumes that each
    are (the front matter goes with the first chapter, and a single chapter over the limit is a volume alone)."""
    pdf = pdf or folder / "book.pdf"
    if pdf.stat().st_size <= limit:
        return [pdf]
    parts = chapters(folder, pdf)
    if not parts:
        raise BookPdfError(f"{pdf.name} is over the limit and has no chapters to cut it at")
    out_dir.mkdir(parents=True, exist_ok=True)
    total = len(_reader(pdf).pages)
    ranges = [(1, parts[0].last), *[(c.first, c.last) for c in parts[1:]]]
    ranges[-1] = (ranges[-1][0], total)
    # each chapter cut once; a volume's size is taken as the sum of its chapters' (each repeats the fonts, so the
    # sum is above the real size and a volume never passes the limit)
    pieces = [(first, last, cut(pdf, first, last, out_dir / f".part-{n}.pdf").stat().st_size)
              for n, (first, last) in enumerate(ranges)]
    groups: list[tuple[int, int]] = []
    start, end, size = pieces[0]
    for first, last, more in pieces[1:]:
        if size + more <= limit:
            end, size = last, size + more
            continue
        groups.append((start, end))
        start, end, size = first, last, more
    groups.append((start, end))
    for n in range(len(pieces)):
        (out_dir / f".part-{n}.pdf").unlink(missing_ok=True)
    return [cut(pdf, first, last, out_dir / f"{pdf.stem}-vol{n}.pdf") for n, (first, last) in
            enumerate(groups, start=1)]


SENT_LOG = ".law/sent-chapters.txt"  # the chapters already sent to the owner, one file per line
TICKED = re.compile(r"^\s*- \[[xX]\]\s*(.+?)\s*$")


def _sends(plan: str) -> list[tuple[str, str]]:
    """(ticket, chapter file) for every ticked ticket that sends a chapter, in plan order."""
    found = []
    for line in plan.splitlines():
        if (ticked := TICKED.match(line)) and (tag := SENDS_TAG.search(ticked.group(1))):
            found.append((ticked.group(1).split()[0], tag.group(1)))
    return found


def _sent(folder: Path, plan: str) -> set[tuple[str, str]]:
    """The (ticket, file) pairs already sent. The log has one "<ticket> <file>" line a send; a line with the file
    alone (written before sends were kept per ticket) stands for the first ticket that sent that file."""
    log = folder / SENT_LOG
    lines = [ln.split() for ln in log.read_text().splitlines()] if log.is_file() else []
    sent = {(ln[0], ln[1]) for ln in lines if len(ln) == 2}
    legacy = {ln[0] for ln in lines if len(ln) == 1}
    for ticket, file in _sends(plan):
        if file in legacy:
            sent.add((ticket, file))
            legacy.discard(file)
    return sent


def due_chapters(folder: Path, plan: str) -> list[str]:
    """Chapter files a ticked `[sends chapters/<file>.md]` ticket has not had sent yet: a chapter goes to the owner
    when it is finished and again when a later ticket (a deepening pass) improves it, once per batch."""
    sent = _sent(folder, plan)
    due: list[str] = []
    for ticket, file in _sends(plan):
        if (ticket, file) not in sent and file not in due and (folder / file).is_file():
            due.append(file)
    return due


def mark_sent(folder: Path, file: str, plan: str) -> None:
    """Record the send for every ticked ticket of the plan that sends this file."""
    log = folder / SENT_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    sent = _sent(folder, plan)
    with log.open("a") as fh:
        for ticket, sends in _sends(plan):
            if sends == file and (ticket, file) not in sent:
                fh.write(f"{ticket} {file}\n")


def _linked(reader: PdfReader, last_page: int) -> set[str]:
    """The named destinations the links on pages 1..last_page go to (the contents pages come before chapter 1)."""
    names: set[str] = set()
    for page in reader.pages[:last_page]:
        for ref in page.get("/Annots") or []:
            annot = ref.get_object()
            if annot.get("/Subtype") != "/Link":
                continue
            action = annot.get("/A")
            dest = annot.get("/Dest") if "/Dest" in annot else (action.get_object().get("/D") if action else None)
            if dest is not None:
                dest = dest.get_object() if hasattr(dest, "get_object") else dest
                if isinstance(dest, str):
                    names.add(str(dest))
    return names


def toc_problems(folder: Path) -> list[str]:
    """What keeps the contents from taking the reader to each chapter: in book.pdf a chapter with no destination,
    or one the contents pages do not link to; in book.html one its table of contents does not link to (owner
    2026-12-12: "make sure the table of content is clickable and hyperlink to the actual page")."""
    pdf, html = folder / "book.pdf", folder / "book.html"
    files = [(md, chapter_heading(md)) for md in sorted((folder / "chapters").glob("*.md"))]
    heads = [(str(md.relative_to(folder)), head) for md, head in files if head is not None]
    if not heads or not pdf.is_file():
        return []
    problems: list[str] = []
    reader = _reader(pdf)
    dests = destinations(reader)
    starts = [dests[ident] for _, (_, ident) in heads if ident in dests]
    linked = _linked(reader, min(starts) - 1) if starts else set()
    for file, (title, ident) in heads:
        if ident not in dests:
            problems.append(f"book.pdf has no destination for {file} ({title}): its `#` heading is not in the PDF")
        elif ident not in linked:
            problems.append(f"book.pdf's contents do not link to {file} ({title})")
    if html.is_file():
        text = html.read_text(errors="replace")
        if 'id="TOC"' not in text:
            problems.append("book.html has no table of contents (pandoc --toc)")
        else:
            problems += [f"book.html's contents do not link to {file} ({title})" for file, (title, ident) in heads
                         if f'href="#{ident}"' not in text or f'id="{ident}"' not in text]
    return problems
