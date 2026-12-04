"""The web is every agent's default: every role is told how to search, and every OpenCode agent can run
`law search` and fetch pages (owner 2026-11-24)."""

from __future__ import annotations

from pathlib import Path

from law import roles

ROLES = Path(__file__).parents[2] / "settings" / "roles.yaml"


def test_every_role_is_told_how_to_search() -> None:
    r = roles.load(ROLES)
    for name in r.roles:
        prompt = r.system_prompt(name)
        assert "law search" in prompt and "web_search tool" in prompt, name


def test_every_role_trusts_the_web_over_its_training_and_knows_the_date() -> None:
    """Owner 2026-12-04: agents get the latest facts from the web, not their compressed knowledge. A reviewer scored
    a correct design 1/5 for citing iOS 26 and WWDC26 ("hallucinated future versions") because it did not know the
    date and trusted its memory."""
    from datetime import date

    r = roles.load(ROLES)
    for name in r.roles:
        live, rendered = r.system_prompt(name, date(2026, 12, 4)), r.system_prompt(name)
        assert "Today is Friday 04 December 2026." in live, name
        assert "Run `date`" in rendered and "Today is" not in rendered, name  # agent configs outlive the day
        assert "search it before you call it invented or outdated" in live, name


def test_the_reviewer_checks_unfamiliar_facts_on_the_web_before_failing_them() -> None:
    from law.handlers.core import RUBRIC

    assert "web_search" in RUBRIC and "before you call it invented" in RUBRIC
