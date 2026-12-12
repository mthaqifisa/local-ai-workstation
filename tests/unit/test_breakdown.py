"""A book's chapter tickets broken into section tickets when their milestone starts (law.breakdown)."""

from __future__ import annotations

from pathlib import Path

from law import breakdown
from law.handlers.tasks import next_ticket, tick_split_parents

PLAN = ("# Plan\n\n## Build version 1\n\n### M1 Front\n- [x] B-1 cover\n- [ ] B-2 ch 0 [sends chapters/00-a.md]\n"
        "### M2 Data\n- [ ] B-3 ch 8.1-8.6 data [sends chapters/08-data.md]\n- [ ] B-4 ch 8.7-8.11 data\n")


def test_due_tickets_are_the_milestones_open_ones_not_yet_asked() -> None:
    assert breakdown.due(PLAN, "M2 Data", set()) == [
        ("B-3", "B-3 ch 8.1-8.6 data [sends chapters/08-data.md]"), ("B-4", "B-4 ch 8.7-8.11 data")]
    assert breakdown.due(PLAN, "M2 Data", {"B-3"}) == [("B-4", "B-4 ch 8.7-8.11 data")]
    split = PLAN.replace("- [ ] B-4 ch 8.7-8.11 data\n", "- [ ] B-4 ch 8.7-8.11 data\n  - [ ] B-4.1 HA\n")
    assert breakdown.due(split, "M2 Data", set()) == [("B-3", "B-3 ch 8.1-8.6 data [sends chapters/08-data.md]")]
    assert breakdown.milestone_of(PLAN, "B-4") == "M2 Data"
    assert breakdown.siblings(PLAN, "M2 Data", "B-3") == "- B-4 ch 8.7-8.11 data"


def test_parts_are_renumbered_and_never_send() -> None:
    reply = ("Here:\n- [ ] B-3.1 research ch 8 [est 2h]\n* [ ] B-3.4 8.2 protection [sends chapters/08-data.md]\n"
             "- [ ] B-9.1 not ours\n- [ ] B-3.7 8.3 HA (acceptance: x) [est 1h]\n")
    assert breakdown.parts(reply, "B-3") == ["  - [ ] B-3.1 research ch 8 [est 2h]", "  - [ ] B-3.2 8.2 protection",
                                             "  - [ ] B-3.3 8.3 HA (acceptance: x) [est 1h]"]
    assert breakdown.parts("KEEP", "B-3") == []
    assert breakdown.parts("- [ ] B-3.1 only one", "B-3") == []


def test_parts_go_under_their_ticket_and_the_parent_is_ticked_with_them(tmp_path: Path) -> None:
    law = tmp_path / ".law"
    law.mkdir()
    plan = law / "PLAN.md"
    plan.write_text(PLAN.replace("- [ ] B-2", "- [x] B-2"))
    assert breakdown.insert(plan, "B-3", ["  - [ ] B-3.1 research", "  - [ ] B-3.2 protection"])
    assert not breakdown.insert(plan, "B-9", ["  - [ ] B-9.1 x"])
    assert "- [ ] B-3 ch 8.1-8.6 data [sends chapters/08-data.md]\n  - [ ] B-3.1 research\n  - [ ] B-3.2 protection" \
        "\n- [ ] B-4" in plan.read_text()
    assert next_ticket(tmp_path, 1) == ("M2 Data", "B-3.1 research")
    plan.write_text(plan.read_text().replace("- [ ] B-3.1", "- [x] B-3.1").replace("- [ ] B-3.2", "- [x] B-3.2"))
    assert tick_split_parents(tmp_path) == ["B-3"]  # its [sends] tag then sends the chapter
    breakdown.record(tmp_path, "B-3")
    assert breakdown.asked(tmp_path) == {"B-3"}
