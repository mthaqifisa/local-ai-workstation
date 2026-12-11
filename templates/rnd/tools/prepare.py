"""Size every rendered diagram for the page: its natural size, never wider than the text column.

A diagram's natural size: Mermaid's from the SVG tools/build.sh keeps in build/diagrams/ (CSS px x 0.75 pt; the
PNG cannot tell, because mmdc shrinks a PNG wider than 800 px), Graphviz's from its PNG (rendered at 216 dpi, 3 px
per point). A diagram
narrower than the column keeps its natural size (no blown-up text); a wider one is scaled down to the column.
tools/verify.py fails the build when that scaling would make its text unreadable: split such a diagram.
Figures are numbered here, in order, the same way for the PDF and the HTML: a captioned image with
{#fig:<name>} is Figure N, and the text refers to it as @fig:<name>, which becomes a link "Figure N" (an older
`@fig:<name>`{=typst} is read the same way). For the HTML, whose captions pandoc does not number, the caption is
prefixed "Figure N: "; Typst numbers its own captions in the same order.
The book is book.md (its metadata and any front matter) followed by chapters/*.md in name order
(01-intro.md, 02-licensing.md, ...).
Usage: python3 tools/prepare.py <project folder> build/book.render.md [pdf|html]
"""

from __future__ import annotations

import re
import struct
import sys
from pathlib import Path

TEXT_W_PT = 470.6  # A4 (595.3 pt) minus 2 x 2.2 cm margins
DOT_PX_PER_PT = 3.0
PX_PT = 0.75  # one CSS pixel in points
# label size at natural size: Mermaid's 16 px, Graphviz's 14 pt, an architecture diagram's smallest text (its flow
# labels, 11.5 px; `law diagram`, ADR-0038)
FONT_PT = {".mmd": 12.0, ".dot": 14.0, ".arch": 8.6}
VIEWBOX = re.compile(r'viewBox="[-\d.]+\s+[-\d.]+\s+([\d.]+)\s+([\d.]+)"')
IMAGE = re.compile(r"!\[(?P<cap>[^\]]*)\]\((?P<path>[^)\s]+)\)(?P<attrs>\{[^}]*\})?")
FIGURE = re.compile(r"^!\[(?P<cap>[^\]]+)\]\([^)\s]+\)(?:\{[^}]*\})?\s*$", re.MULTILINE)  # alone: a numbered figure
LABEL = re.compile(r"#(fig:[\w-]+)")
FIG_REF = re.compile(r"`?@(fig:[\w-]+)(?:`\{=\w+\})?")


def png_size(path: Path) -> tuple[int, int] | None:
    if not path.is_file():
        return None  # tools/verify.py reports it
    head = path.read_bytes()[:24]
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    w, h = struct.unpack(">II", head[16:24])
    return w, h


def source_of(path: Path) -> str:
    """The extension of the diagram source a rendered PNG came from (Mermaid when there is none)."""
    if path.with_suffix(".arch.yaml").is_file():
        return ".arch"
    return ".dot" if path.with_suffix(".dot").is_file() else ".mmd"


def natural_pt(path: Path) -> tuple[float, float, float] | None:
    """A rendered diagram's natural width and height in points, and its label size in points."""
    if path.suffix.lower() != ".png":
        return None
    src = source_of(path)
    if src == ".arch":  # `law diagram render` writes the SVG beside the PNG
        svg = path.with_suffix(".svg")
        m = VIEWBOX.search(svg.read_text(errors="replace")) if svg.is_file() else None
        return None if m is None else (float(m.group(1)) * PX_PT, float(m.group(2)) * PX_PT, FONT_PT[src])
    if src == ".mmd":
        svg = path.parents[1] / "build" / path.parent.name / path.with_suffix(".svg").name
        m = VIEWBOX.search(svg.read_text(errors="replace")) if svg.is_file() else None
        if m is None:
            return None  # not built from Mermaid here (or not built yet): tools/verify.py reports stale renders
        return float(m.group(1)) * PX_PT, float(m.group(2)) * PX_PT, FONT_PT[src]
    size = png_size(path)
    return None if size is None else (size[0] / DOT_PX_PER_PT, size[1] / DOT_PX_PER_PT, FONT_PT[src])


def width_pct(path: Path) -> int | None:
    nat = natural_pt(path)
    return None if nat is None else max(10, min(100, round(nat[0] / TEXT_W_PT * 100)))


def prepare(text: str, root: Path) -> str:
    def fix(m: re.Match[str]) -> str:
        attrs = m.group("attrs") or ""
        path = m.group("path")
        if "width=" in attrs or not path.startswith("diagrams/"):
            return m.group(0)
        pct = width_pct(root / path)
        if pct is None:
            return m.group(0)
        inner = attrs[1:-1].strip() if attrs else ""
        return f"![{m.group('cap')}]({path}){{{(inner + ' ') if inner else ''}width={pct}%}}"

    return IMAGE.sub(fix, text)


# A heading the writer numbered (`## 7.1 Double-entry`, `# 7. The core ledger`). When the book numbers its own
# headings, automatic numbering is switched off for all of them, or the reader sees "1.1 7.1" (seen 2026-11-26).
HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.MULTILINE)
SELF_NUMBERED = re.compile(r"^(?:Chapter\s+)?\d+(?:\.\d+)*\.?\s+\S")
FENCED = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)

# Code listings from the document's code repo (ADR-0032): book.md names it (`code-repo: ~/SourceCode/<name>`), and a
# listing is a fenced block that names its file, so every listing is the tested code, never a pasted copy:
#   ```{.go include="services/ledger/main.go"}             the whole file
#   ```{.go include="services/ledger/main.go" lines="10-40"}  a line range
#   ```{.go include="services/ledger/main.go" region="post"}  between the lines that say "region: post" and
#   ```                                                         "endregion: post" (any comment style)
INCLUDE = re.compile(r"^(?P<fence>```|~~~)[ \t]*\{(?P<attrs>[^}\n]*\binclude=\"[^\"]+\"[^}\n]*)\}[ \t]*\n"
                     r"(?P<body>.*?)^(?P=fence)[ \t]*$", re.MULTILINE | re.DOTALL)
ATTR = re.compile(r'(\w+)="([^"]*)"')
LANG = re.compile(r"(?:^|\s)\.([\w+#-]+)")
CODE_REPO = re.compile(r"^code-repo:[ \t]*[\"']?([^\"'\n]+?)[\"']?[ \t]*$", re.MULTILINE)


def code_repo(root: Path) -> Path | None:
    """The code repo book.md names (`code-repo:` in its metadata), or None."""
    book = root / "book.md"
    m = CODE_REPO.search(book.read_text()) if book.is_file() else None
    if not m:
        return None
    raw = m.group(1).strip()
    return Path.home() / raw[2:] if raw.startswith("~/") else Path(raw)


def listing(repo: Path | None, attrs: str) -> tuple[str, str]:
    """(code, label) for an include block's attributes. Raises ValueError with what is wrong."""
    a = dict(ATTR.findall(attrs))
    if repo is None:
        raise ValueError("an include needs `code-repo:` in book.md")
    rel = a["include"]
    file = (repo / rel).resolve()
    if not file.is_relative_to(repo.resolve()) or not file.is_file():
        raise ValueError(f"{rel} is not a file in the code repo")
    lines = file.read_text().splitlines()
    label = rel
    if "region" in a:
        name = a["region"]
        start = next((i for i, ln in enumerate(lines) if re.search(rf"\bregion:\s*{re.escape(name)}\s*$", ln)), None)
        end = next((i for i, ln in enumerate(lines)
                    if re.search(rf"\bendregion:\s*{re.escape(name)}\s*$", ln) and (start is None or i > start)), None)
        if start is None or end is None:
            raise ValueError(f"{rel} has no region {name!r} (lines saying `region: {name}` and `endregion: {name}`)")
        lines = lines[start + 1:end]
    elif "lines" in a:
        m = re.fullmatch(r"(\d+)-(\d+)", a["lines"].strip())
        first, last = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if not m or first < 1 or last < first or last > len(lines):
            raise ValueError(f"{rel}: lines {a['lines']!r} are not a range within its {len(lines)} lines")
        lines = lines[first - 1:last]
        label = f"{rel}, lines {first}-{last}"
    return "\n".join(lines).rstrip() + "\n", label


def include_code(text: str, root: Path) -> str:
    """Each include block becomes its code, under a line naming the file (a bad include is left for verify.py)."""
    repo = code_repo(root)

    def fill(m: re.Match[str]) -> str:
        try:
            code, label = listing(repo, m.group("attrs"))
        except (ValueError, OSError):
            return m.group(0)
        lang = LANG.search(m.group("attrs"))
        fence = m.group("fence")
        return f"*`{label}`*\n\n{fence}{lang.group(1) if lang else ''}\n{code}{fence}"

    return INCLUDE.sub(fill, text)


def unnumber_headings(text: str) -> str:
    """Mark every heading {.unnumbered} when the writer numbers headings themselves (outside code blocks)."""
    code = [(m.start(), m.end()) for m in FENCED.finditer(text)]

    def outside(pos: int) -> bool:
        return not any(a <= pos < b for a, b in code)

    heads = [m for m in HEADING.finditer(text) if outside(m.start())]
    if not any(SELF_NUMBERED.match(m.group(2)) for m in heads):
        return text

    def mark(m: re.Match[str]) -> str:
        if not outside(m.start()) or m.group(2).rstrip().endswith("}"):
            return m.group(0)
        return f"{m.group(1)} {m.group(2)} {{.unnumbered}}"

    return HEADING.sub(mark, text)


def figure_numbers(text: str) -> dict[str, int]:
    """Each figure label and its number: the captioned images standing alone, in order."""
    numbers: dict[str, int] = {}
    for n, m in enumerate(FIGURE.finditer(text), start=1):
        label = LABEL.search(m.group(0))
        if label:
            numbers[label.group(1)] = n
    return numbers


def number_figures(text: str, target: str) -> str:
    numbers = figure_numbers(text)

    def ref(m: re.Match[str]) -> str:
        n = numbers.get(m.group(1))
        return f"[Figure\u00a0{n}](#{m.group(1)})" if n else m.group(0)  # verify.py reports an unknown label

    text = FIG_REF.sub(ref, text)
    if target == "html":
        count = 0

        def caption(m: re.Match[str]) -> str:
            nonlocal count
            count += 1
            return m.group(0).replace(f"![{m.group('cap')}]", f"![Figure\u00a0{count}: {m.group('cap')}]", 1)

        text = FIGURE.sub(caption, text)
    return text


def parts(root: Path) -> list[Path]:
    """book.md, then the chapters in order."""
    return [root / "book.md", *sorted((root / "chapters").glob("*.md"))]


def source_text(root: Path) -> str:
    return "\n\n".join(p.read_text().rstrip() for p in parts(root) if p.is_file()) + "\n"


def main() -> None:
    root, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
    target = sys.argv[3] if len(sys.argv) > 3 else "pdf"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(number_figures(unnumber_headings(prepare(include_code(source_text(root), root), root)), target))


if __name__ == "__main__":
    main()
