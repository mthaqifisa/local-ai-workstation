"""Every diagram eval case renders through the real layout engine and browser with no check problems, and every name
and flow label in its spec is in the drawing (ADR-0038). Needs `law install --only diagram-tools` and Playwright."""

from __future__ import annotations

from html import escape
from pathlib import Path

import pytest

from law import diagram
from law.diagram import judge
from law.diagram.spec import Message, walk

pytestmark = pytest.mark.integration
CASES = judge.cases_in(Path(__file__).parents[2] / "evals" / "diagrams")


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_each_case_draws_cleanly(case: Path, tmp_path: Path) -> None:
    files, problems = diagram.render_file(case, tmp_path)
    assert problems == []
    svg = files[0].read_text()
    spec = diagram.load(case)
    said = [m.label for m, _ in walk(spec.steps) if isinstance(m, Message)]
    carried = [line for m, _ in walk(spec.steps) if isinstance(m, Message) for line in m.payload]
    for text in [spec.title, *(e.label for e in spec.edges if e.label), *(g.label for g in spec.groups), *said,
                 *carried]:
        assert escape(text, quote=True) in svg
    assert files[1].read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
