"""Ticket time estimates and the project's expected finish (owner 2026-11-24).

The planner writes an estimate on every ticket (`[est 45m]`, `[est 2h]`, `[est 1d]`). Raw model estimates are often
off by a large factor, so LAW calibrates them with this project's own record: the pace is the time the finished
tickets really took divided by what was estimated for them, and it scales every open estimate. A ticket without an
estimate counts as the median time of the finished ones. A running ticket that passes its due time gets a new due
time from the time it has already taken, so the countdown never sits at zero.

Tickets run one after another (one build session per project), so the project's finish is the running ticket's
due time plus the calibrated estimates of every ticket still to do.

QA and fix rounds are LAW's own stages, so no planner estimates them (owner 2026-11-27: they showed no time). QA
and the editor tag each bug with the time to fix it (`[est 20m]` on its title line). A running review round is
timed by its own pace (units done so far), a fix round by its bugs' estimates and, once it has fixed some, by its
own rate; later rounds by the rounds this project already finished.

The steps before the owner's Go (research and writing, the proposal's review, delivery, the tickets) are timed in
board._proposal_items: by the proposal's own pace (its finished sections), else by LAW's record of how long the same
step took before (law.stage_times).
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from typing import Any

EST = re.compile(r"\s*\[\s*est(?:imate)?\s*[:=]?\s*(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hrs?|hours?|d|days?)\s*\]",
                 re.IGNORECASE)
UNIT_S = {"m": 60, "h": 3600, "d": 86400}
PACE_MIN, PACE_MAX = 0.25, 6.0
PACE_SAMPLES = 2  # finished tickets with an estimate before the pace replaces 1.0
OVERRUN_EXTRA = 0.25  # an overrunning ticket is given a quarter of its elapsed time more ...
OVERRUN_MIN_S = 300  # ... and at least five minutes


def parse(text: str) -> tuple[str, float | None]:
    """The text without its `[est …]` tag, and the estimate in seconds (None when there is none)."""
    m = EST.search(text)
    if not m:
        return text, None
    seconds = float(m.group(1)) * UNIT_S[m.group(2)[0].lower()]
    return (text[:m.start()] + text[m.end():]).strip(), seconds if seconds > 0 else None


def review_expect(started: float, unit_at: float, unit: int, total: int) -> float | None:
    """A running review round's length from its own pace. Section `unit` of `total` began at `unit_at`, so `unit`
    units were done by then: the whole-document unit and the sections before it (`total + 1` units in all)."""
    if unit < 1 or total < unit or unit_at <= started:
        return None
    return (unit_at - started) / unit * (total + 1)


def fix_expect(open_est: list[float | None], fixed: int = 0, elapsed: float = 0.0) -> float | None:
    """A fix round's length: the open bugs' estimates (an untagged bug counts as the median tagged one); once the
    running round has fixed some, its own rate per bug for the bugs still open."""
    if fixed > 0 and elapsed > 0:
        return elapsed + len(open_est) * elapsed / fixed
    known = [e for e in open_est if e]
    if not known:
        return None
    typical = statistics.median(known)
    return sum(e or typical for e in open_est)


@dataclass
class Item:
    """One ticket as the forecast sees it."""
    id: str
    column: str  # todo, progress, done, ...
    est: float | None = None
    started: float | None = None
    finished: float | None = None
    expect: float | None = None  # LAW's own figure for a stage (QA or fix round): used as is, not scaled by pace
    basis: str = ""  # what the figure rests on, for the card's tooltip
    stage: bool = False  # a QA or fix round: it neither sets the pace nor counts in the typical ticket


@dataclass
class Forecast:
    pace: float = 1.0
    samples: int = 0
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)  # id -> {"expect", "due", "overrun"}
    due: float | None = None  # the project's expected finish (open dev tickets)
    remaining: int = 0  # open tickets counted
    unknown: int = 0  # open tickets with no estimate and no history to stand in for one

    def project(self, now: float) -> dict[str, Any] | None:
        if self.due is None:
            return None
        return {"due": self.due, "left_s": max(0.0, self.due - now), "pace": round(self.pace, 2),
                "samples": self.samples, "remaining": self.remaining, "unknown": self.unknown}


def forecast(items: list[Item], now: float) -> Forecast:
    spans = [(i, i.finished - i.started) for i in items  # finished tickets and the time they really took
             if not i.stage and i.column == "done" and i.started and i.finished and i.finished > i.started]
    timed = [(i.est, took) for i, took in spans if i.est]
    fc = Forecast()
    if len(timed) >= PACE_SAMPLES:
        fc.pace = min(PACE_MAX, max(PACE_MIN, sum(t for _, t in timed) / sum(e for e, _ in timed)))
        fc.samples = len(timed)
    typical = statistics.median(took for _, took in spans) if spans else None

    def expect(i: Item) -> float | None:
        if i.stage:
            return i.expect
        return i.est * fc.pace if i.est else typical

    clock = now
    opened = False
    for i in items:
        if i.column == "progress":
            span = expect(i)
            if span is None:
                fc.unknown += 1
                continue
            start = i.started or now
            elapsed = max(0.0, now - start)
            overrun = elapsed >= span
            due = now + max(OVERRUN_MIN_S, elapsed * OVERRUN_EXTRA) if overrun else start + span
            fc.tickets[i.id] = {"expect": span, "due": due, "overrun": overrun, **_basis(i)}
            clock, opened = max(clock, due), True
            fc.remaining += 1
    for i in items:
        if i.column == "todo":
            span = expect(i)
            if span is None:
                fc.unknown += 1
                continue
            fc.tickets[i.id] = {"expect": span, **_basis(i)}
            clock += span
            opened = True
            fc.remaining += 1
    fc.due = clock if opened else None
    return fc


def _basis(i: Item) -> dict[str, str]:
    return {"basis": i.basis} if i.basis else {}
