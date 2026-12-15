"""The independent verdict on a rendered architecture diagram, and the diagram eval (ADR-0038).

Pass = the deterministic checks (law.diagram.check, plus every text measured in the browser) AND the judge: the
diagram_reviewer role (a vision model of another family than the writers) scores the picture against RUBRIC, through
the job queue like any other request. Reports are written from the raw results only.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from law import client
from law.diagram import render_file
from law.diagram.spec import Spec, load

CRITERIA = ("flow", "layout", "labels", "grouping", "finish", "fidelity")
PASS = 4  # every criterion at least this

RUBRIC = """Score the diagram in the picture (an architecture diagram; with type: flow a process flow, flowchart or
swimlane diagram; with type: sequence a sequence diagram) from 1 (poor) to 5 (board-ready) on each criterion:
- flow: the main path reads at a glance in one direction; arrows clearly show who calls or feeds whom (or which step
  follows which, and which branch a decision takes; in a sequence diagram, the numbered calls read top to bottom
  and each reply is clearly the answer to its call)
- layout: nothing overlaps or is cramped; few crossings; aligned; whitespace balanced; no wasted area
- labels: every component or step has a clear name (and technology, where given); every flow label says what
  moves or which outcome it is; a payload card sits with the message that carries it; text is legible
- grouping: tiers, zones, boundaries or swimlanes are meaningful and visually clear (a flow without lanes: its
  shapes say what each step is: start, step, decision, end; a sequence diagram: its alt, opt, loop and par frames
  hold the right messages and say their condition)
- finish: consistent, professional style; icons fit what they stand for (a named product shows its own
  logo, never an emoji); it looks like an enterprise figure, not a sketch
- fidelity: every component and flow (every message and payload line) in the spec is drawn, with nothing invented
  or dropped
Reply with JSON only:
{"scores": {"flow": n, "layout": n, "labels": n, "grouping": n, "finish": n, "fidelity": n},
 "problems": ["<what a reader would trip on, and the fix>", ...], "summary": "<one sentence>"}"""


@dataclass
class Verdict:
    scores: dict[str, int]
    problems: list[str]
    summary: str

    @property
    def passed(self) -> bool:
        return all(self.scores.get(c, 0) >= PASS for c in CRITERIA)


def parse(text: str) -> Verdict:
    """The judge's JSON (inside a code fence or chatter is fine); a missing criterion scores 0."""
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("the judge did not answer with JSON")
    data = json.loads(m.group(0))
    raw = data.get("scores") or {}
    scores = {c: int(raw.get(c, 0)) if str(raw.get(c, "")).strip().isdigit() else 0 for c in CRITERIA}
    problems = [str(p) for p in data.get("problems") or []][:12]
    return Verdict(scores, problems, str(data.get("summary", "")))


def prompt(spec: Spec) -> str:
    listed = yaml.safe_dump(spec.model_dump(by_alias=True, exclude_defaults=True), sort_keys=False, width=110)
    return f"{RUBRIC}\n\nTHE SPEC THE DIAGRAM WAS DRAWN FROM:\n{listed}"


def judge(base: str, png: Path, spec: Spec) -> Verdict:
    """Ask the diagram_reviewer role, through LAW's queue (it loads the model when its turn comes)."""
    job = client.run(base, "ask", {"role": "diagram_reviewer", "quality": False, "prompt": prompt(spec),
                                   "images": [str(png)]}, source="eval", priority=2)
    if job["status"] != "done":
        raise RuntimeError(f"judge job {job['id']} {job['status']}: {job.get('error')}")
    return parse(str((job.get("result") or {}).get("answer", "")))


@dataclass
class CaseResult:
    case: str
    problems: list[str] = field(default_factory=list)
    scores: dict[str, int] = field(default_factory=dict)
    judge_problems: list[str] = field(default_factory=list)
    summary: str = ""
    passed: bool = False
    error: str = ""
    seconds: float = 0.0


def run(base: str, cases: list[Path], out_dir: Path) -> list[CaseResult]:
    """Render each spec, check it, have it judged; results.json and report.md in out_dir, from the raw results."""
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[CaseResult] = []
    for src in cases:
        t0 = time.monotonic()
        res = CaseResult(src.name.removesuffix(".arch.yaml"))
        try:
            files, res.problems = render_file(src, out_dir)
            verdict = judge(base, files[-1], load(src))
            res.scores, res.judge_problems, res.summary = verdict.scores, verdict.problems, verdict.summary
            res.passed = not res.problems and verdict.passed
        except Exception as exc:  # report the case, keep the suite going
            res.error = f"{type(exc).__name__}: {exc}"
        res.seconds = round(time.monotonic() - t0, 1)
        results.append(res)
    (out_dir / "results.json").write_text(json.dumps([asdict(r) for r in results], indent=2) + "\n")
    (out_dir / "report.md").write_text(report(results))
    return results


def report(results: list[CaseResult]) -> str:
    ok = sum(r.passed for r in results)
    lines = [f"# Architecture diagram eval: {ok}/{len(results)} passed",
             "", f"Pass = no check problems and every judge score >= {PASS} ({', '.join(CRITERIA)}).", "",
             "| case | checks | " + " | ".join(CRITERIA) + " | pass |", "|---" * (len(CRITERIA) + 3) + "|"]
    for r in results:
        checks = "error" if r.error else ("ok" if not r.problems else f"{len(r.problems)} problem(s)")
        cells = " | ".join(str(r.scores.get(c, "-")) for c in CRITERIA)
        lines.append(f"| {r.case} | {checks} | {cells} | {'yes' if r.passed else 'no'} |")
    for r in results:
        detail = [*(f"- check: {p}" for p in r.problems), *(f"- judge: {p}" for p in r.judge_problems)]
        if r.error:
            detail.insert(0, f"- error: {r.error}")
        if detail or r.summary:
            lines += ["", f"## {r.case}", "", *(([r.summary, ""]) if r.summary else []), *detail]
    return "\n".join(lines) + "\n"


def cases_in(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.arch.yaml"))


__all__ = ["CRITERIA", "RUBRIC", "Verdict", "cases_in", "judge", "parse", "report", "run"]
