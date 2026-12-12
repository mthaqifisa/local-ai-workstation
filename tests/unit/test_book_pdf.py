"""Cutting a built book into chapters, sending finished chapters, and the contents check (law.book_pdf)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject

from law import book_pdf


def _link(writer: PdfWriter, page: int, dest: str) -> None:
    annot = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): ArrayObject([FloatObject(v) for v in (50, 700, 300, 720)]),
        NameObject("/Dest"): TextStringObject(dest)})
    writer.add_annotation(page, annot)


def _book(folder: Path, *, link: tuple[str, ...] = ("alpha", "beta"), html: bool = True) -> Path:
    """A built book: cover (1), contents (2), chapter 1 (3-4), chapter 2 (5-6)."""
    (folder / "chapters").mkdir(parents=True)
    (folder / "chapters" / "01-alpha.md").write_text("```\n# not a heading\n```\n# 1 Alpha\n\n## 1.1 More\n")
    (folder / "chapters" / "02-beta.md").write_text("# 2. **Beta** [^ch2-x]\n\ntext\n")
    writer = PdfWriter()
    for _ in range(6):
        writer.add_blank_page(595, 842)
    writer.add_named_destination("alpha", 2)
    writer.add_named_destination("beta", 4)
    for dest in link:
        _link(writer, 1, dest)
    with (folder / "book.pdf").open("wb") as fh:
        writer.write(fh)
    if html:
        (folder / "book.html").write_text('<nav id="TOC"><a href="#alpha">1</a><a href="#beta">2</a></nav>'
                                          '<h1 id="alpha">1 Alpha</h1><h1 id="beta">2 Beta</h1>')
    return folder / "book.pdf"


@pytest.mark.parametrize(("heading", "ident"), [
    ("7. The Core Ledger", "the-core-ledger"),
    ("7.1 Double-entry design", "double-entry-design"),
    ("Intro {#start .unnumbered}", "start"),
    ("Why **this** `code` and [a link](https://x.y) [^ch1-a]", "why-this-code-and-a-link"),
    ("2026", "section"),
    ("Appendix A: Glossary {.unnumbered}", "appendix-a-glossary"),
])
def test_identifier_follows_pandoc(heading: str, ident: str) -> None:
    assert book_pdf.identifier(heading) == ident


def test_chapters_are_found_with_their_pages_and_cut_out(tmp_path: Path) -> None:
    _book(tmp_path)
    found = book_pdf.chapters(tmp_path)
    assert [(c.file, c.title, c.first, c.last) for c in found] == [
        ("chapters/01-alpha.md", "1 Alpha", 3, 4), ("chapters/02-beta.md", "2. Beta", 5, 6)]
    chapter, pdf = book_pdf.chapter_pdf(tmp_path, "chapters/02-beta.md", tmp_path / "out")
    assert chapter.first == 5 and pdf.name == "02-beta.pdf" and len(PdfReader(pdf).pages) == 2
    with pytest.raises(book_pdf.BookPdfError):
        book_pdf.chapter_pdf(tmp_path, "chapters/03-none.md", tmp_path / "out")


def test_volumes_cut_a_big_book_at_chapters(tmp_path: Path) -> None:
    pdf = _book(tmp_path)
    assert book_pdf.volumes(tmp_path, 10**9, tmp_path / "v") == [pdf]
    vols = book_pdf.volumes(tmp_path, 1, tmp_path / "v")  # every chapter is over: one volume each
    assert [len(PdfReader(v).pages) for v in vols] == [4, 2]  # the front matter goes with chapter 1
    assert sorted(p.name for p in (tmp_path / "v").iterdir()) == ["book-vol1.pdf", "book-vol2.pdf"]


def test_contents_must_link_every_chapter_in_pdf_and_html(tmp_path: Path) -> None:
    _book(tmp_path / "ok")
    assert book_pdf.toc_problems(tmp_path / "ok") == []
    _book(tmp_path / "pdf", link=("alpha",))
    assert book_pdf.toc_problems(tmp_path / "pdf") == ["book.pdf's contents do not link to chapters/02-beta.md "
                                                       "(2. Beta)"]
    _book(tmp_path / "html")
    (tmp_path / "html" / "book.html").write_text("<h1>no contents</h1>")
    assert book_pdf.toc_problems(tmp_path / "html") == ["book.html has no table of contents (pandoc --toc)"]
    folder = tmp_path / "missing"
    _book(folder)
    (folder / "chapters" / "03-gamma.md").write_text("# 3 Gamma\n")
    assert book_pdf.toc_problems(folder)[0].startswith("book.pdf has no destination for chapters/03-gamma.md")
    assert book_pdf.toc_problems(tmp_path / "nothing") == []  # no book yet


def test_finished_chapters_are_due_once(tmp_path: Path) -> None:
    _book(tmp_path)
    plan = ("### M1 Part one\n- [x] B-3 1 recipe (acceptance: ...) [est 30m] [sends chapters/01-alpha.md]\n"
            "- [ ] B-4 2 recipe [sends chapters/02-beta.md]\n- [x] B-5 x [sends chapters/09-gone.md]\n"
            "- [X] B-6 again [SENDS chapters/01-alpha.md]\n")
    assert book_pdf.due_chapters(tmp_path, plan) == ["chapters/01-alpha.md"]
    book_pdf.mark_sent(tmp_path, "chapters/01-alpha.md")
    assert book_pdf.due_chapters(tmp_path, plan) == []
    assert book_pdf.due_chapters(tmp_path, plan.replace("- [ ] B-4", "- [x] B-4")) == ["chapters/02-beta.md"]
