"""Ticket estimates and the project's expected finish (owner 2026-11-24)."""

from __future__ import annotations

import pytest

from law.board import plan_tickets
from law.estimate import OVERRUN_MIN_S, Item, forecast, parse

NOW = 1_800_000_000.0


@pytest.mark.parametrize(("text", "title", "seconds"), [
    ("Write §1.1 (acceptance: builds) [est 40m]", "Write §1.1 (acceptance: builds)", 2400),
    ("Split [est 1.5h] the file", "Split the file", 5400),
    ("Big one [Est: 2 days]", "Big one", 172800),
    ("No estimate", "No estimate", None),
    ("Zero [est 0m]", "Zero", None),
])
def test_parse(text: str, title: str, seconds: float | None) -> None:
    assert parse(text) == (title, seconds)


def test_plan_tickets_strip_the_tag() -> None:
    [t] = plan_tickets("### M1 A\n- [ ] K-1 Do it (acceptance: works) [est 30m]\n")
    assert t["est"] == 1800 and "[est" not in t["title"] and "[est" not in t["details"]


def test_raw_estimates_before_any_history() -> None:
    fc = forecast([Item("K-1", "progress", 600, started=NOW - 120), Item("K-2", "todo", 1200)], NOW)
    assert fc.pace == 1.0
    assert fc.tickets["K-1"] == {"expect": 600, "due": NOW + 480, "overrun": False}
    assert fc.due == NOW + 480 + 1200 and fc.remaining == 2


def test_pace_from_finished_tickets_scales_the_rest() -> None:
    items = [Item("K-1", "done", 600, NOW - 3000, NOW - 1800),  # took 1200 for 600: twice as long
             Item("K-2", "done", 600, NOW - 1800, NOW - 600),
             Item("K-3", "todo", 900)]
    fc = forecast(items, NOW)
    assert fc.pace == 2.0 and fc.samples == 2
    assert fc.tickets["K-3"]["expect"] == 1800 and fc.due == NOW + 1800


def test_overrun_gets_a_new_due_time() -> None:
    fc = forecast([Item("K-1", "progress", 600, started=NOW - 4000)], NOW)
    assert fc.tickets["K-1"]["overrun"] is True
    assert fc.tickets["K-1"]["due"] == NOW + 1000  # a quarter of the 4000 s taken
    short = forecast([Item("K-1", "progress", 60, started=NOW - 100)], NOW)
    assert short.tickets["K-1"]["due"] == NOW + OVERRUN_MIN_S


def test_no_estimate_uses_the_typical_finished_time() -> None:
    items = [Item("K-1", "done", None, NOW - 900, NOW - 300), Item("K-2", "todo")]
    fc = forecast(items, NOW)
    assert fc.tickets["K-2"]["expect"] == 600 and fc.unknown == 0


def test_nothing_to_go_on() -> None:
    fc = forecast([Item("K-1", "todo")], NOW)
    assert fc.due is None and fc.unknown == 1 and fc.project(NOW) is None


def test_pace_is_clamped() -> None:
    items = [Item("K-1", "done", 60, NOW - 100_000, NOW - 50_000), Item("K-2", "done", 60, NOW - 50_000, NOW)]
    assert forecast(items, NOW).pace == 6.0


# ---- QA and fix rounds (owner 2026-11-27: they showed no time) ----------------------------------------------------


def test_review_round_timed_by_its_own_pace() -> None:
    from law.estimate import review_expect

    # section 3 of 3 began 90 min in: the whole-document unit and two sections took 30 min each, 4 units in all
    assert review_expect(NOW, NOW + 5400, 3, 3) == 7200
    assert review_expect(NOW, NOW, 1, 3) is None and review_expect(NOW, NOW + 60, 4, 3) is None


def test_fix_round_from_bug_estimates_then_its_own_rate() -> None:
    from law.estimate import fix_expect

    assert fix_expect([600, 1200, None]) == 600 + 1200 + 900  # an untagged bug counts as the median tagged one
    assert fix_expect([None, None]) is None
    assert fix_expect([600, 600], fixed=2, elapsed=1800) == 1800 + 2 * 900  # 15 min a bug so far, 2 still open


def test_rounds_are_used_as_is_and_never_set_the_pace() -> None:
    items = [Item("K-1", "done", 600, NOW - 3000, NOW - 1800), Item("K-2", "done", 600, NOW - 1800, NOW - 600),
             Item("qa-v1-1", "done", None, NOW - 9000, NOW - 3000, stage=True),
             Item("fix-v1-1", "todo", None, expect=1000, basis="QA's estimates", stage=True),
             Item("qa-v1-2", "todo", None, expect=None, stage=True)]
    fc = forecast(items, NOW)
    assert fc.pace == 2.0  # from K-1 and K-2 only; the QA round's 100 min do not count
    assert fc.tickets["fix-v1-1"] == {"expect": 1000, "basis": "QA's estimates"}
    assert fc.due == NOW + 1000 and fc.unknown == 1  # a round with no figure is reported, not guessed


def test_a_bugs_estimate_is_the_tag_on_its_title() -> None:
    from law.bugs import parse as parse_bugs

    [bug] = parse_bugs("# Bugs\n## BUG-1 · open · QA · 2026-11-27 10:00\nTotal is wrong [est 20m]\nSeverity: minor\n")
    assert bug.est == 1200 and bug.severity == "minor"
