#!/usr/bin/env python3
"""Book reviewer calibration (ADR-0007 for documents): which model makes the best rubric reviewer on a long chapter?

    book_review_calibration.py snapshot --source ~/RnD/<book>      # copies the book once, with the planted errors
    book_review_calibration.py run --model gemma-4-31b-8bit [--repeats 2]
    book_review_calibration.py report                              # table from every run in ~/LAW/outputs/judge/

The code-answer calibration (scripts/judge_calibration.py) grades short answers in one prompt. A book's reviewer is an
agent on a chapter longer than some models' context (seen 2026-11-29: Gemma re-read a 37,800-word chapter for hours).
This runs LAW's own review stage (`task_review` without the project's QA round: same rubric, prompt, read limits,
guards and verdict parsing) on one identical copy of the chapter per run, with only the reviewer's model swapped, and
measures: planted errors caught (trained/evals/book-review-calibration.yaml), whether a score came back, minutes,
and every issue raised, kept for a person to judge the false alarms.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from law.handlers.base import Runtime  # noqa: E402 - the repo's own package, importable once src/ is on the path
from law.paths import LawPaths  # noqa: E402

SET_FILE = REPO / "trained" / "evals" / "book-review-calibration.yaml"
SKIP = shutil.ignore_patterns(".git", "node_modules", "target", "build", ".gradle", "__pycache__", ".venv")
# the trial's review stage payload, without "project": the review runs the rubric reviewer only, no editor or QA
REQUEST = ("Write three sections of chapter 7 (Core ledger) of a technical book to the book's standard: plain-language "
           "openings, full technical depth, diagrams, complete compilable Go and Java code with tests, failure modes "
           "and decision records, every fact cited. Built to PDF and HTML.")


def folder() -> Path:
    return LawPaths.from_env().cache / "book-review-calibration"


def snapshot(source: Path) -> Path:
    """One copy of the book's working tree (its bug list included) with every planted error, shared by all runs."""
    data = yaml.safe_load(SET_FILE.read_text())
    base = folder() / "base"
    if base.exists():
        shutil.rmtree(base)
    shutil.copytree(source, base, ignore=SKIP, symlinks=True)
    chapter = base / data["file"]
    text = chapter.read_text()
    for item in data["items"]:
        if text.count(item["find"]) != 1:
            raise SystemExit(f"{item['id']}: the text to change must occur once in {data['file']}")
        text = text.replace(item["find"], item["plant"])
    chapter.write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=base, check=True)  # agents run git; give them a repo of their own
    subprocess.run(["git", "add", "-A"], cwd=base, check=True)
    subprocess.run(["git", "-c", "user.name=calibration", "-c", "user.email=calibration@example.com", "commit", "-q",
                    "-m", "calibration snapshot"], cwd=base, check=True)
    return base


def caught(item: dict[str, Any], text: str) -> bool:
    low = text.lower()
    return any(all(word.lower() in low for word in alt) for alt in item["catch"])


async def one_run(model: str, rep: int) -> dict[str, Any]:
    from law.handlers import project as _registers_project_specs  # noqa: F401
    from law.handlers import tasks

    paths = LawPaths.from_env()
    rt = Runtime.load(paths)
    work = folder() / "runs" / f"{model}-r{rep}"
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(folder() / "base", work, symlinks=True)
    own = rt.model_id
    rt.__dict__["model_id"] = lambda role: model if role == "reviewer" else own(role)  # the reviewer only
    replies: list[str] = []
    real_run = tasks.__dict__["run_cmd"]

    async def keep(ctx: Any, cmd: list[str], **kw: Any) -> str:
        out: str = await real_run(ctx, cmd, **kw)
        replies.append(tasks.parse_opencode_events(out))
        return out

    tasks.__dict__["run_cmd"] = keep
    log: list[str] = []

    async def progress(message: str, **_: Any) -> None:
        log.append(f"{time.strftime('%H:%M:%S')} {message}")

    payload = {"prompt": REQUEST, "dir": str(work), "role": "writer", "rubric_ref": "project.review", "version": 1,
               "spec_args": {"name": "Calibration book", "out": "docs/proposal", "version": 1, "kind": "document",
                             "spec_file": ".law/PROMPT.md (the agreed plan)"},
               "timeout_s": 2 * 3600, "_carry": {"answer": "Chapter 7 sections 7.1-7.3 written; checks pass."}}
    async def thought(text: str) -> None:
        return None

    ctx = SimpleNamespace(job=SimpleNamespace(payload=payload, id=f"bookcal-{model}-{rep}", parent=None),
                          progress=progress, thought=thought, cancel_event=asyncio.Event(),
                          check_cancel=lambda: None)
    t0 = time.monotonic()
    error = None
    review: dict[str, Any] = {}
    try:
        done = await asyncio.wait_for(tasks.make_handlers(rt)["task_review"](ctx), timeout=2 * 3600 + 600)
        review = done.result.get("review", {})
    except Exception as exc:  # a run that fails is a result too
        error = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        tasks.__dict__["run_cmd"] = real_run
    minutes = round((time.monotonic() - t0) / 60, 1)
    text = json.dumps(review) + "\n".join(replies)
    items = yaml.safe_load(SET_FILE.read_text())["items"]
    return {"model": model, "repeat": rep, "minutes": minutes, "error": error, "score": review.get("score"),
            "unscored": bool(review.get("unscored")) or review.get("score") is None,
            "caught": [i["id"] for i in items if caught(i, text)], "planted": len(items),
            "issues": review.get("issues", []), "summary": review.get("summary", ""), "log": log[-60:]}


def run(model: str, repeats: int) -> Path:
    rows = []
    for rep in range(repeats):
        row = asyncio.run(one_run(model, rep))
        rows.append(row)
        print(f"{model} r{rep}: caught {len(row['caught'])}/{row['planted']} score {row['score']} "
              f"{row['minutes']} min {row['error'] or ''}", flush=True)
    out = LawPaths.from_env().outputs / "judge" / f"book-{time.strftime('%Y%m%d-%H%M%S')}-{model}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"model": model, "rows": rows}, indent=1))
    return out


def report(where: Path) -> str:
    lines = ["| Reviewer | Runs | Planted caught (mean) | Scored | Median min | Errors | Issues raised (mean) |",
             "|---|---|---|---|---|---|---|"]
    for f in sorted(where.glob("book-*.json")):
        rows = json.loads(f.read_text())["rows"]
        ok = [r for r in rows if not r["error"]]
        lines.append(
            f"| {rows[0]['model']} | {len(rows)} | "
            f"{statistics.mean(len(r['caught']) for r in ok) if ok else 0:.1f}/{rows[0]['planted']} | "
            f"{sum(not r['unscored'] for r in ok)}/{len(rows)} | "
            f"{statistics.median(r['minutes'] for r in rows):.0f} | {len(rows) - len(ok)} | "
            f"{statistics.mean(len(r['issues']) for r in ok) if ok else 0:.1f} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--source", type=Path, required=True)
    r = sub.add_parser("run")
    r.add_argument("--model", required=True)
    r.add_argument("--repeats", type=int, default=2)
    sub.add_parser("report")
    args = ap.parse_args(argv)
    if args.cmd == "snapshot":
        print(snapshot(args.source.expanduser()))
    elif args.cmd == "run":
        print(run(args.model, args.repeats))
    else:
        print(report(LawPaths.from_env().outputs / "judge"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
