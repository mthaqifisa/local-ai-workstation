"""Search and multi-step task handlers (OpenCode runs the coding and research agents)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from law import book_kit, book_pdf, breakdown, bugs, deliver, lead, leftovers, specs, web
from law.board import ID_END
from law.handlers.base import Runtime, Stalled, Steered, run_cmd
from law.handlers.core import PASS_SCORE, answer, parse_verdict
from law.lessons import INSTRUCTION as LESSON_RULE
from law.lessons import Lessons
from law.paths import display
from law.project_memory import FOLDER, ProjectMemory, project_listing
from law.projects import Projects
from law.queue.worker import JOB_TIMEOUT_S, Context, Done, Fatal, Outcome, Stages

# Roles whose output is code or files get a translated brief, an independent review and one fix pass by default.
REVIEWED_ROLES = {"coder", "writer", "designer", "architect", "analyst"}

TRANSLATE = """Write the brief for a {role} agent.

The user's REQUEST:
{request}

Project folder: {folder}
Files there now:
{listing}

Plan and progress recorded so far:
{memory}{fixed}{choose}"""

# A pipeline (e.g. /proposal) that fixes the deliverables and structure: the brief must work within them.
FIXED = """

The agent will ALSO receive these fixed instructions from the pipeline, word for word. Your brief must not
contradict them or name other deliverables, files or structure; concentrate on the request's content (scope,
users, requirements, constraints, acceptance criteria) and leave format and file names to these instructions:
{spec}"""

# A coder request without a folder: the translator names the project folder; LAW validates and creates it, so
# every project gets its own folder (never ~/SourceCode itself, never an unrelated project).
CHOOSE_FOLDER = """

Existing projects in {root}: {projects}
Begin your reply with one line `Project folder: {root}/<name>`. Use an existing project's folder only when the
REQUEST refers to that project by name. Otherwise choose a new, short kebab-case name: the project name the user
gave, or one that describes the project. Then write the brief."""
PROJECT_LINE = re.compile(r"^\W*Project folder:\**\s*`?([^`\s]+)`?\s*$", re.MULTILINE | re.IGNORECASE)
PROJECT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

NEW_PROJECT_MEMORY = ("Create the project in a new folder ~/SourceCode/<project-name>/, named after the project the "
                      "user named. Never write files directly in ~/SourceCode or into another project's folder.\n"
                      f"In the new project folder, create {FOLDER}/ first: {FOLDER}/PROMPT.md holding the brief "
                      f"below word for word, plus {FOLDER}/RESEARCH.md, {FOLDER}/PLAN.md (numbered steps with "
                      f"checkboxes and gates) and {FOLDER}/PROGRESS.md (done, gate output, next step), and keep "
                      f"them current after every step. Never write secrets into {FOLDER}/.")

CODE_RUBRIC = """You are reviewing work for production use at a bank. Score it 1-5:
5 = correct, complete, clean, well tested, docs accurate; 4 = solid, cosmetic issues only;
3 = works but has a real defect (wrong/misleading docs, dead code, missing edge case, weak tests);
2 = significant bugs or gaps; 1 = broken or missing.
Check: does it do what was asked; correctness and edge cases; tests meaningful; docstrings and README match the
code; no dead code; types and error handling; simplicity: no over-engineering (layers, generic helpers, patterns
or options with one use), simple tasks written simply, and no source or test file over about 400 lines (each is an
issue with a concrete split or simplification). Run the project's checks if you can read how.
Reply with JSON only: {"score": <1-5>, "issues": ["<file:line problem and fix>"], "summary": "<one sentence>"}"""


async def searx(rt: Runtime, query: str, limit: int = 8) -> list[dict[str, Any]]:
    return await web.search(rt.reg.ports.searxng, query, limit)


TOOL_ICONS = {"write": "✏️ writing", "edit": "✏️ editing", "patch": "✏️ patching", "read": "📖 reading",
              "bash": "▶ running", "shell": "▶ running", "grep": "🔎 searching", "glob": "🔎 finding",
              "list": "📂 listing", "webfetch": "🌐 fetching", "todowrite": "🗒 planning"}


def project_folder(brief: str, root: Path) -> Path | None:
    """The folder the translator chose: a valid name directly under the projects root, or None."""
    match = PROJECT_LINE.search(brief)
    if not match:
        return None
    path = Path(match.group(1)).expanduser()
    if not path.is_absolute():
        path = root / path
    name = path.name.lower()
    if path.parent.resolve() != root.resolve() or not PROJECT_NAME.match(name):
        return None
    return root / name


def project_env(project: Path) -> dict[str, str]:
    """Variables `<project>/.law/env.sh` sets or changes (e.g. JAVA_HOME, PATH), written by the environment stage."""
    import os
    import subprocess

    script = project / ".law" / "env.sh"
    if not script.is_file():
        return {}
    out = subprocess.run(["bash", "-c", 'set -a; source "$1" >/dev/null 2>&1; env -0', "_", str(script)],
                         capture_output=True, timeout=30, cwd=project)
    if out.returncode != 0:
        return {}
    pairs = (item.split("=", 1) for item in out.stdout.decode(errors="replace").split("\0") if "=" in item)
    return {k: v for k, v in pairs if os.environ.get(k) != v and k not in {"_", "SHLVL", "PWD", "OLDPWD"}}


def build_section(project: Path, version: int) -> str | None:
    """The `## Build version N` section of .law/PLAN.md (the development milestones), or None."""
    plan = project / ".law" / "PLAN.md"
    text = plan.read_text() if plan.exists() else ""
    head = re.search(rf"^(#+)\s*Build version {version}\b.*$", text, re.IGNORECASE | re.MULTILINE)
    if not head:
        return None
    level = len(head.group(1))
    nxt = re.compile(rf"^#{{1,{level}}}\s", re.MULTILINE).search(text, head.end())
    return text[head.end():nxt.start() if nxt else len(text)]


ID_LINE = re.compile(r"^(\s*- \[)([ xX])(\]\s*)([A-Z][A-Z0-9]*-\d+(?:\.\d+)*)\b")


def tick_split_parents(project: Path) -> list[str]:
    """Tick every ticket whose sub-tickets (P-34.1, P-34.2...) are all ticked; returns the IDs ticked. Seen
    2026-10-29: P-34.4's and P-34's own lines stayed open after their work was committed, and each cost a session
    that only rechecked finished work."""
    plan = project / FOLDER / "PLAN.md"
    if not plan.exists():
        return []
    lines = plan.read_text().splitlines(keepends=True)
    ticked: list[str] = []
    while True:
        state = {m.group(4): m.group(2) != " " for line in lines if (m := ID_LINE.match(line))}
        done = [tid for tid, closed in state.items() if not closed and
                (parts := [c for t, c in state.items() if t.startswith(f"{tid}.")]) and all(parts)]
        if not done:
            break
        for n, line in enumerate(lines):
            if (m := ID_LINE.match(line)) and m.group(4) in done:
                lines[n] = f"{m.group(1)}x{m.group(3)}{line[m.end(3):]}"
        ticked += done
    if ticked:
        plan.write_text("".join(lines))
    return ticked


def plan_complete(project: Path, version: int) -> bool:
    """True when this version's build section exists and every milestone in it is ticked. Other checklists in
    PLAN.md (a proposal's sections, a research plan, another version) do not count."""
    section = build_section(project, version)
    return section is not None and "- [x]" in section.lower() and "- [ ]" not in section


# Markdown allows a heading and a top-level list item to start with a space (seen 2026-10-27: an agent indented a
# whole new milestone by one space, which hid its tickets); a ticket's details are indented two or more.
MILESTONE_HEAD = re.compile(r"^ {0,3}#{3,}\s+(.+?)\s*$")
OPEN_TICKET = re.compile(r"^ ?- \[ \]\s*(.+?)\s*$")
# A line with a ticket ID is a ticket at any indent (seen 2026-10-28: split tickets P-37.2-.5 indented two spaces).
TICKET_ID = re.compile(r"[A-Z][A-Z0-9]*-\d+(?:\.\d+)*")
EST_TAG = re.compile(r"\s*\[\s*est[^\]]*\]", re.IGNORECASE)
OPEN_ID_TICKET = re.compile(r"^\s*- \[ \]\s*([A-Z][A-Z0-9]*-\d+(?:\.\d+)?\b.*?)\s*$")


def uncommitted(project: Path) -> list[str]:
    """Product files with uncommitted changes (LAW's own `.law/` excluded)."""
    import subprocess

    out = subprocess.run(["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True, timeout=30)
    return [ln[3:] for ln in out.stdout.splitlines() if ln[3:] and not ln[3:].startswith(f"{FOLDER}/")]


AUTO_COMMIT_MAX_FILES = 300  # more than this in one ticket is a build output or dependency folder, not work
AUTO_COMMIT_MAX_MB = 20


def _git(project: Path, *args: str) -> str:
    import subprocess

    res = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr.strip()[-400:]}")
    return res.stdout


def head(project: Path) -> str:
    try:
        return _git(project, "rev-parse", "HEAD").strip()
    except RuntimeError:
        return ""  # no commit yet


def tick(project: Path, tid: str) -> bool:
    """Tick ticket `tid` in .law/PLAN.md; False when it is not an open ticket there."""
    plan = project / FOLDER / "PLAN.md"
    if not plan.is_file():
        return False
    text = plan.read_text()
    new, n = re.subn(rf"(?m)^(\s*- )\[ \](\s*{re.escape(tid)}{ID_END})", r"\1[x]\2", text, count=1)
    if n:
        plan.write_text(new)
    return bool(n)


def ticket_open(project: Path, tid: str) -> bool:
    """LAW still has to finish `tid`: it is open in .law/PLAN.md, or the agent ticked it there itself but the last
    commit has it open (seen 2026-11-26: DBTC-12's writer ticked its own line, so LAW skipped the commit and progress
    record and only reported "uncommitted changes")."""
    plan = project / FOLDER / "PLAN.md"
    if not plan.is_file():
        return False
    line = rf"(?m)^\s*- \[ \]\s*{re.escape(tid)}{ID_END}"
    if re.search(line, plan.read_text()):
        return True
    try:
        committed = _git(project, "show", f"HEAD:{FOLDER}/PLAN.md")
    except RuntimeError:
        return False
    return re.search(line, committed) is not None


def record_progress(project: Path, title: str, reply: str) -> None:
    """Add the ticket's entry at the top of .law/PROGRESS.md (newest first)."""
    progress = project / FOLDER / "PROGRESS.md"
    text = progress.read_text() if progress.is_file() else "# Progress\n"
    body = reply.strip()[-1500:] or "(no summary from the agent)"
    entry = f"## {time.strftime('%Y-%m-%d %H:%M')} {title}\n\n{body}\n\n.law/check.sh passed (run by LAW).\n\n"
    at = text.find("\n## ")
    progress.write_text(text[:at + 1] + entry + text[at + 1:] if at >= 0 else text.rstrip() + "\n\n" + entry)


CODE_REPO_NOTE = """This document's working code lives in its own repo, {code_dir} (ADR-0032), not in this folder:
one folder per service under services/<name> (named for what it does), one compose.yaml that starts the whole system
with health checks, and a justfile whose `just check` runs every build, test and lint. A code ticket works only there;
.law/check.sh runs `just check` and starts and stops the system. The chapters quote that code, never a pasted copy:
```{{.go include="services/<name>/<file>" region="<name>"}}``` with an empty body, the region marked in the code by
comment lines `region: <name>` and `endregion: <name>` (or lines="10-40", or the whole file). LAW commits the code
repo as the ticket."""


def commit_code_repo(repo: Path, ticket: str) -> tuple[bool, str]:
    """Commit what a ticket changed in the document's code repo: (changed, problem)."""
    if not (repo / ".git").is_dir():
        return False, ""
    status = [ln for ln in _git(repo, "status", "--porcelain", "--untracked-files=all").splitlines() if ln[3:]]
    if not status:
        return False, ""
    big = [ln[3:] for ln in status if (repo / ln[3:].strip().strip('"')).is_file()
           and (repo / ln[3:].strip().strip('"')).stat().st_size > AUTO_COMMIT_MAX_MB * 1_000_000]
    if len(status) > AUTO_COMMIT_MAX_FILES or big:
        what = ", ".join(big[:5]) if big else f"{len(status)} files"
        return False, (f"LAW did not commit the code repo {repo}: the change has {what}, which looks like build "
                       "output or dependencies. Add those paths to its .gitignore (or delete them), keep the checks "
                       "passing, then stop with your summary.")
    title = EST_TAG.sub("", re.split(r"\s*\(acceptance", ticket, flags=re.IGNORECASE)[0]).strip()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", title or "LAW ticket")
    return True, ""


def finish_ticket(project: Path, ticket: str, reply: str, before: str, elsewhere: bool = False) -> str:
    """After a session whose gate passed: commit its work as the ticket, tick it and record its progress.
    Returns "" when the ticket is done, or the problem the next session must fix."""
    m = TICKET_ID.match(ticket)
    if m is None:
        return ""
    tid = m.group(0)
    title = re.split(r"\s*\(acceptance", ticket, flags=re.IGNORECASE)[0].strip()
    title = EST_TAG.sub("", title).strip()
    status = [ln for ln in _git(project, "status", "--porcelain", "--untracked-files=all").splitlines() if ln[3:]]
    if not status and head(project) == before and not elsewhere:
        return (f"The session for {tid} changed nothing in the project. Do the ticket's work (files and tests), "
                "with .law/check.sh passing, then stop with your summary.")
    big = []
    for line in status:
        path = project / line[3:].strip().strip('"')
        if path.is_file() and path.stat().st_size > AUTO_COMMIT_MAX_MB * 1_000_000:
            big.append(line[3:])
    if len(status) > AUTO_COMMIT_MAX_FILES or big:
        what = ", ".join(big[:5]) if big else f"{len(status)} files"
        return (f"LAW did not commit {tid}: the change has {what}, which looks like build output, downloads or "
                "dependencies, not the ticket's work. Add those paths to .gitignore (or delete them), keep "
                ".law/check.sh passing, then stop with your summary.")
    tick(project, tid)
    record_progress(project, title, reply)
    _git(project, "add", "-A")
    if _git(project, "status", "--porcelain"):
        _git(project, "commit", "-q", "-m", f"{title}\n\n{reply.strip()[-1500:]}".strip())
    return ""


def changed_since(project: Path, since: float, *, code_only: bool = False) -> bool:
    """A file the agent works on (tracked or new, LAW's `.law/` included unless `code_only`) was modified after
    `since` (epoch)."""
    import subprocess

    try:
        out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=project,
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in out.splitlines():
        name = line[3:].strip().strip('"')
        if code_only and name.startswith(f"{FOLDER}/"):
            continue
        path = project / name
        try:
            if path.is_file() and path.stat().st_mtime > since:
                return True
        except OSError:
            continue
    return False


def is_split_of(part: str, whole: str) -> bool:
    """Whether ticket line `part` is a sub-ticket of ticket line `whole` (P-29.1 of P-29). Seen 2026-10-29: the agent
    split P-29 in its plan; LAW took the changed next ticket for "done" and ended a session that had just read 25
    minutes for that work."""
    a, b = TICKET_ID.match(part), TICKET_ID.match(whole)
    return a is not None and b is not None and a.group(0).startswith(f"{b.group(0)}.")


def next_ticket(project: Path, version: int) -> tuple[str, str] | None:
    """The first unticked ticket of this version's build: (its milestone heading, the ticket line), or None. A ticket
    split into unticked sub-tickets (P-34 into P-34.1, P-34.2...) gives way to them, so each gets its own session."""
    milestone, found = "", []
    for line in (build_section(project, version) or "").splitlines():
        if head := MILESTONE_HEAD.match(line):
            milestone = head.group(1)
        elif ticket := OPEN_TICKET.match(line) or OPEN_ID_TICKET.match(line):
            found.append((milestone, ticket.group(1)))
    ids = [TICKET_ID.match(text) for _, text in found]
    for (milestone, text), tid in zip(found, ids, strict=True):
        if tid is None or not any(o is not None and o.group(0).startswith(f"{tid.group(0)}.") for o in ids):
            return milestone, text
    return None


TOC_HEAD = ("The book's contents must link every chapter to its page (LAW checks book.pdf and book.html after "
            "each ticket). Fix the chapter heading or the build so these pass: ")
CHAPTER_SENT = ("📘 {name}: {title} is written and passed the book's checks ({pages} pages). The whole book still "
                "goes through the final review; the finished book comes here and by email.")


# Development runs one fresh agent session per ticket (ADR-0019): measured on the 27B coder, replies grow with the
# context (median 150 output tokens below a 15K prompt, 702 above 70K; p90 1.3K -> 6.6K), and a milestone-long
# session reached 70K+ and was compacted. After each ticket LAW runs the project's gate itself.
TICKETS_PER_STAGE = 20  # a stage still ends with its milestone; this only bounds a runaway loop
IDLE_SESSIONS = 2  # sessions in a row that tick nothing and fix no failing gate end the stage, as before
# A stage is one job run, which the worker stops at JOB_TIMEOUT_S (seen 2026-10-26: a milestone stage failed at 6 h
# and used up a retry). It starts no ticket after STAGE_BUDGET_S, caps each session to the time left, and ends cleanly
# when one runs out: the next stage continues the milestone in a fresh job.
STAGE_BUDGET_S = 4 * 3600
STAGE_MARGIN_S = 10 * 60
MIN_SESSION_S = 30 * 60
CHECK_SCRIPT = f"{FOLDER}/check.sh"
CHECK_TIMEOUT_S = 30 * 60
CHECK_TAIL = 3000
# A gate step that never ran but did not fail the script (seen 2026-11-25: DBTC-8's check.sh ran
# `go -C code/ledger gofmt -l .`, Go answered "go gofmt: unknown command" on stderr, the captured list was empty and
# the formatting check passed every time). Only messages that mean the command itself does not exist or was misused.
GATE_STEP_BROKEN = re.compile(r"(?im)^(?:.*: command not found|\S+(?: \S+)?: unknown command\b.*|"
                              r"unknown (?:shorthand )?flag: .*|Unknown command: .*)$")
GATE_BROKEN_HEAD = f"{CHECK_SCRIPT} passed, but a step in it never ran: "


def broken_gate_steps(output: str) -> list[str]:
    """Lines of a passing gate run that show one of its own commands did not exist or was called wrongly."""
    return list(dict.fromkeys(m.group(0).strip() for m in GATE_STEP_BROKEN.finditer(output)))[:5]
# LAW does a ticket's bookkeeping (2026-11-24): agents spent over half of their model turns editing PLAN.md and
# PROGRESS.md and running git, at 15-45 s a turn on the local model. LAW already runs the gate after every ticket;
# when it passes, LAW commits the work with the ticket's ID, ticks it and records the agent's reply as its progress.
# The owner's work cycle for a ticket (2026-12-03, watching HabitSpend's H-7 run its UI tests 21 times in 89 min, one
# test after each edit, with throwaway diagnostic tests): code the whole ticket until complete, test everything, fix
# every failure, test everything again, and loop. The run goes to a log (2026-12-04: H-11's first full run put 24K
# characters of test output into the agent's context, which tipped it into compaction and a re-read of 8 files).
TEST_CYCLE = ("Work in rounds on the whole ticket, not one piece of it at a time: first code all of the ticket until "
              "it is complete, with its tests; then run everything (.law/check.sh: the build and the full test suite) "
              "in one run, list every failure, fix all of them, and run everything again; repeat until it all "
              "passes. Run it into a log, never onto the screen: `bash .law/check.sh > $TMPDIR/check.log 2>&1; "
              "echo rc=$?; tail -n 30 $TMPDIR/check.log`, then search the log for the failures (errors, failed "
              "tests) instead of reading all of it. Do not test after each single edit or run single tests one by "
              "one, and do not write scratch or diagnostic tests: read the failure messages and the test log instead.")
TICKET_SESSION = ("This session: ticket {ticket} (milestone {milestone}). Do only this ticket: its work and tests, "
                  "with .law/check.sh passing. " + TEST_CYCLE + " Then stop and reply in a few lines: what you did, "
                  "any decision or "
                  "gotcha the next session needs, anything the owner must confirm by hand, and the check result. "
                  "LAW then runs .law/check.sh itself, commits your work as the ticket, ticks it on the board and "
                  "records your reply in .law/PROGRESS.md: do not commit, tick the ticket or edit .law/PROGRESS.md "
                  "(that replaces the bookkeeping steps described above). Split a ticket that turns out too big in "
                  ".law/PLAN.md as described, then do its first part.")
# A ticket is a story-sized change: the session scans the project for what exists (no duplicates), then reads only
# what the ticket touches. Seen 2026-10-27: every Pantry session spent 25-75 min re-reading the codebase first.
TARGETED = ("Work like a developer picking up one story: do not read the whole codebase. The project map below lists "
            "every file with its size. Scan, don't read: use the map and `rg <name>` to check whether what this "
            "ticket needs already exists (reuse it, never build it twice); then open only the files this ticket "
            "changes and their tests, and treat the rest as new work.\n\nProject map (lines, file):\n{map}")
MAP_LIMIT = 200
SOURCE_FILE = re.compile(r"\.(?:java|kt|kts|ts|tsx|js|jsx|mjs|py|go|swift|rs|sql|css|scss|html|vue|svelte|sh|ya?ml|"
                         r"json|xml|toml|md)$")


def project_map(project: Path) -> str:
    """Tracked source, test and config files with their line counts (no lock files, assets or LAW's memory)."""
    import subprocess

    out = subprocess.run(["git", "ls-files"], cwd=project, capture_output=True, text=True, timeout=30).stdout
    files = [f for f in out.splitlines() if SOURCE_FILE.search(f) and not f.startswith((f"{FOLDER}/", "docs/"))
             and not f.endswith(("package-lock.json", "pnpm-lock.yaml", "yarn.lock"))]
    rows = []
    for name in files[:MAP_LIMIT]:
        try:
            lines = (project / name).read_text(errors="replace").count("\n")
        except OSError:
            continue
        rows.append(f"{lines:>5} {name}")
    if len(files) > MAP_LIMIT:
        rows.append(f"  ... {len(files) - MAP_LIMIT} more (git ls-files)")
    return "\n".join(rows) or "(no files yet)"


# A writing session paged through its 2,600-line chapter again and again to find its place and match its style
# (seen 2026-11-26/27: DBTC-12, 22.2 read for 1-2 hours before writing). The map gives every heading's line and size,
# so a session opens only the lines it needs (the read tool's offset and limit).
CHAPTER_MAP = ("Chapter map (line: heading, lines in that part). Open only what this ticket needs, by line, with the "
               "read tool's offset and limit; never page through a whole chapter:\n{map}")
CHAPTER_MAP_LIMIT = 160


def chapter_map(project: Path) -> str:
    """Each chapter's headings (levels 1-3) with their line and the length of the part under them."""
    rows: list[str] = []
    for chapter in sorted((project / "chapters").glob("*.md")):
        lines = chapter.read_text(errors="replace").splitlines()
        heads, fence = [], False
        for n, line in enumerate(lines, start=1):
            if line.lstrip().startswith(("```", "~~~")):
                fence = not fence
            elif not fence and re.match(r"#{1,3} \S", line):
                heads.append((n, line.count("#", 0, 4), line.lstrip("#").strip()))
        rows.append(f"{chapter.relative_to(project)} ({len(lines)} lines)")
        for i, (n, level, title) in enumerate(heads):
            size = (heads[i + 1][0] if i + 1 < len(heads) else len(lines) + 1) - n
            rows.append(f"{n:>6}: {'  ' * (level - 1)}{title[:90]} ({size})")
    if len(rows) > CHAPTER_MAP_LIMIT:
        rows = [*rows[:CHAPTER_MAP_LIMIT], f"  ... {len(rows) - CHAPTER_MAP_LIMIT} more (rg -n '^#' chapters/)"]
    return "\n".join(rows)


# A ticket session used to open .law/PROMPT.md, PLAN.md and PROGRESS.md (and STYLE.md for a book) before any work:
# 5-7 minutes a ticket on the local model (2026-11-24 trial; 10 % of all agent time measured across jobs), and
# PROGRESS.md grows with every ticket. LAW gives their current, relevant part instead.
CONTEXT_HEAD = ("LAW's copy of what you need from {folder}/ (current as of this session; do not open PROMPT.md, "
                "PLAN.md, PROGRESS.md or STYLE.md again unless the ticket needs something older than this):")
PROGRESS_ENTRIES = 2
CONTEXT_CHARS = {"PROMPT.md": 6000, "STYLE.md": 4000, "PROGRESS.md": 3000}


def _head(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n[... cut]"


def milestone_board(project: Path, version: int, milestone: str) -> str:
    """The ticket's milestone from the board: its heading and every ticket line with its tick."""
    section = build_section(project, version) or ""
    lines, inside = [], False
    for line in section.splitlines():
        if head := MILESTONE_HEAD.match(line):
            inside = head.group(1) == milestone
            if inside:
                lines.append(line)
            continue
        if inside and line.strip():
            lines.append(line)
    return "\n".join(lines)


def ticket_context(project: Path, version: int, milestone: str) -> str:
    """The brief, the ticket's milestone, the latest progress entries and (for a book) the style guide."""
    law = project / FOLDER
    parts = [CONTEXT_HEAD.format(folder=FOLDER)]

    def read(name: str) -> str:
        path = law / name
        return path.read_text(errors="replace").strip() if path.is_file() else ""

    if brief := read("PROMPT.md"):
        parts.append(f"--- {FOLDER}/PROMPT.md (the agreed brief) ---\n{_head(brief, CONTEXT_CHARS['PROMPT.md'])}")
    if board := milestone_board(project, version, milestone):
        parts.append(f"--- {FOLDER}/PLAN.md, this milestone ---\n{board}")
    progress = read("PROGRESS.md")
    entries = re.split(r"(?m)^(?=## )", progress)
    latest = "".join([e for e in entries if e.startswith("## ")][:PROGRESS_ENTRIES])  # newest first
    if latest.strip():
        parts.append(f"--- {FOLDER}/PROGRESS.md, latest {PROGRESS_ENTRIES} entries ---\n"
                     f"{_head(latest.strip(), CONTEXT_CHARS['PROGRESS.md'])}")
    if style := read("STYLE.md"):
        parts.append(f"--- {FOLDER}/STYLE.md ---\n{_head(style, CONTEXT_CHARS['STYLE.md'])}")
    return "\n\n".join(parts) if len(parts) > 1 else ""


FIRST_TICKET = ("This session: .law/PLAN.md has no build section for this version yet. Write it as described "
                "above, then do its first ticket (code and tests, passing) and stop with a short reply: LAW commits "
                "and ticks it.")
ALL_TICKED = "Every ticket is ticked: fix the problem above, commit, and stop."
# OpenCode continues a session on its own after it compacts one (seen 2026-10-27: P-22.4's session went on to
# P-22.5, so LAW never checked P-22.4). LAW ends a session once its ticket is ticked and committed.
TICKET_DONE = "ticket done"
GATE_FAILED = ("LAW checked the last ticket and it is not done:\n\n{problem}\n\nFix this first (open only the files "
               "the output names), run .law/check.sh until it passes, and commit the fix with the ticket's ID. Then "
               "carry on with the ticket below.\n\n")


def describe_opencode_line(line: str) -> str | None:
    """Turn one `opencode run --format json` event into a short, readable progress line (or None to skip)."""
    if not line.startswith("{"):
        return None
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    part = ev.get("part") or {}
    if part.get("type") != "tool" or (part.get("state") or {}).get("status") != "completed":
        return None
    tool = str(part.get("tool", ""))
    args = (part.get("state") or {}).get("input") or {}
    target = args.get("filePath") or args.get("command") or args.get("pattern") or args.get("path") or args.get("url")
    if tool.startswith("mac_"):
        return f"🖥 {tool[4:].replace('_', ' ')}"
    if tool == "webfetch" and target:  # the site only, so chat apps don't render the URL as a link card
        host = re.sub(r"^\w+://", "", str(target)).split("/", 1)[0]
        return f"🌐 reading {'web search' if host.startswith(('127.0.0.1', 'localhost')) else host}"
    label = TOOL_ICONS.get(tool, f"🔧 {tool}")
    if not target:
        return label
    lines = [ln.strip() for ln in str(target).replace(str(Path.home()), "~").splitlines() if ln.strip()]
    if tool in ("bash", "shell"):  # (shell in OpenCode 2) what ran, not the boilerplate around it (every command
        # starts with sourcing env.sh)
        heredoc = next((i for i, ln in enumerate(lines) if "<<" in ln), None)  # after it: data, not commands
        lines = lines[:heredoc + 1] if heredoc is not None else lines
        meaningful = [BANNER.sub("", BOILERPLATE_PREFIX.sub("", ln)).strip() for ln in lines
                      if not BOILERPLATE_LINE.match(ln)]
        lines = [ln for ln in meaningful if ln] or lines
        return f"{label} {' ; '.join(lines)[:140]}"
    text = lines[0] if lines else ""
    return f"{label} {text[:140]}"


BOILERPLATE_LINE = re.compile(r"^(?:source \S*env\.sh|cd \S+|echo [\"']?=+[^;&|]*[\"']?)\s*;?\s*$")
BANNER = re.compile(r"echo\s+([\"'])=+[^\"']*\1\s*(?:;|&&)\s*")  # echo "=== X ===";  between commands
BOILERPLATE_PREFIX = re.compile(r"^(?:(?:source \S*env\.sh|cd \S+)\s*(?:&&|;)\s*)+")


# An agent that changes no file for this long is stuck (seen: a 2h20m re-read loop across context compactions).
# It is stopped and its session resumed with a nudge to build and fix, at most STALL_NUDGES times.
STALL_MINUTES = 25
EMPTY_REVIEW_CHARS = 400  # a review shorter than this has no findings to state a verdict from
OWNER_NOTE_HEAD = "A note from the owner"
OWNER_NOTE = (OWNER_NOTE_HEAD + " while you work (from Telegram):\n\n{note}\n\nTake it into account, then carry on "
              "with the current step.")
STALL_NUDGES = 3
# A read-only session (QA, design review, code review) that shows no action for this long is stalled too (seen
# 2026-12-07: QA's request was throttled by the model server's memory guard and never returned; with no guard for
# read-only roles QA waited 80 minutes until the owner's step was cancelled by hand).
REVIEW_STALL_MINUTES = 30
REVIEW_STALL_NUDGE = ("Your last step got no result for {minutes} minutes. Carry on with your task from where you "
                      "were, and finish with your report.")
DB_LOCKED = "database is locked"
DB_LOCKED_WAITS_S = (10, 30, 90)
# The model server refused a session's context as too big for memory (seen 2026-11-24: an editor session reached an
# uncached 35K tokens and oMLX's prefill guard answered 400 "prefill_memory_exceeded", which failed the whole project).
# The same session would be refused again, so LAW starts the task afresh in a new session, at most FRESH_STARTS times.
TOO_BIG = "prefill_memory_exceeded"
FRESH_STARTS = 2
# The model server's memory was briefly full because another request ran at the same time (seen 2026-11-26 15:37:
# the owner asked Tony for a PDF while the writer worked; oMLX aborted both at 46.7 GB, "process memory limit
# exceeded", and the build stopped until the owner pressed Retry). That passes: wait, then continue the same session.
# OpenCode quits on two hiccups a session survives (seen 2026-11-27, QA round 1 failed three times on them and waited
# 3 h for a retry): a tool call made while it compacts the context, and a tool call LAW's permission guard refused.
# The same session continues, told what happened.
SESSION_HICCUPS = ("Tool call not allowed while generating summary", "rejected permission to use this specific tool")
SESSION_HICCUP_RESUMES = 3
SESSION_HICCUP_RESUME = ("Your last tool call did not run: it was refused, or came while your notes were being "
                         "summarised. Do not repeat a refused call (search instead of reading a file whole). Continue "
                         "the task where you stopped and finish it as it asked.")
MEMORY_BUSY = "process memory limit exceeded"
# Three waits were not enough while chat kept arriving every few minutes (seen 2026-12-02: two proposal sections
# each hit the guard four times in 25 min and the pipeline stopped); oMLX recovers within a second each time, so
# LAW keeps waiting, five minutes at a time, up to about an hour and never past the stage's own deadline.
MEMORY_BUSY_WAITS_S = (60, 180, 300, 300, 300, 300, 300, 300, 300, 300, 300, 300)
MEMORY_BUSY_RESUME = ("The model server was briefly out of memory and your last step did not run. Continue where you "
                      "left off.")
NUDGE = ("You have not changed any file for {minutes} minutes. Stop reading and exploring. If the plan or the "
         "project does not exist yet, write it now: the build section of .law/PLAN.md, then the first ticket's "
         "files. Otherwise run the project's build or tests now, fix the first error they report (open only the "
         "file it names), and repeat. "
         "If the error is a library class or method that does not exist (cannot find symbol, does not override), "
         "run `law api <Class> [member]` once for the real signatures instead of guessing again. "
         "Commit when a gate passes.")
# A ticket session nudged twice in a row without saving anything is too big to start (seen 2026-10-28: P-22 and P-33
# planned their whole ticket in reasoning for hours; splitting P-22 by hand unblocked it).
SPLIT_NUDGE = ("Twice now you have saved nothing for {minutes} minutes: this ticket is too big to start in one step. "
               "Split it now in .law/PLAN.md into sub-tickets <ID>.1, <ID>.2, ... replacing its line, each one layer "
               "or one file (e.g. migration; entity and repository; service logic and its tests; API and its tests), "
               "then write the first sub-ticket at once, run the checks, commit it and tick it.")
# A ticket session that stalls with its work done but uncommitted (seen 2026-10-28/29: the P-35 spec was complete but
# kept being polished; P-34.6's test and gate passed, then 35 min of rereading the plan): LAW runs the gate itself.
COMMIT_NUDGE = ("LAW ran .law/check.sh: it passes, with your changes to {files}. If the ticket is complete, stop "
                "now and reply with your summary: LAW commits and ticks it. If something in the ticket is still "
                "missing, do that first.")
UNCOMMITTED_HEAD = "Uncommitted changes were left behind: "  # the gate passed; only the commit is missing
# Writers, researchers and designers produce documents: the nudge is to save work, a section at a time.
NUDGE_DOCS = ("You have not saved anything for {minutes} minutes. Save your work now: write the next section of the "
              "document to its file (at most about 1,500 words per write, appending section by section), tick it in "
              ".law/PLAN.md, and continue the same way. Do not write the whole document in one step.")
# Reading library internals (decompiling jars, hunting jars on disk) to learn an API: seen in four coder runs,
# costing hours each. The sanctioned way is one `law api` call (law.apilookup). After LIB_DIG_LIMIT such commands
# in one step the agent is stopped and resumed with LIB_NUDGE.
LIB_DIG_LIMIT = 3


def reads_law_internals(summary: str, repo: Path, home: Path) -> bool:
    """An agent reading LAW's own source or its state folder (secrets): seen 2026-10-26, a coder reading LAW's
    cli.py, deliver.py and paths.py to learn how `law send` finds the Telegram token."""
    return str(repo / "src" / "law") in summary.replace("~", str(Path.home())) or \
        str(home / "state") in summary.replace("~", str(Path.home()))


READ_LIMIT = 20  # files read or searched since the last save (seen: every ticket opened with 25 min of reading)
READ_NUDGE = ("You have read enough to start. Write the change for the current ticket now (code and its test), run "
              "the checks, and read more only where the output points.")
# The same file opened again and again (seen 2026-10-28: P-33 read the same five files three times in an hour, each
# time after its context was compacted). A file edited since counts afresh: reading it back to check is fine.
REREAD_LIMIT = 3
REREAD_NUDGE = ("You have opened {name} {times} times this session. You know what it says: write the change now, "
                "in the smallest next step (one file), run the checks, and read again only where the output points.")
BLIND_EDIT_LIMIT = 15  # saved files in a row without a build or test run (seen: 1.5 h of test edits, none run)
RUNS_CHECKS = re.compile(r"\b(?:npm (?:run )?(?:test|build)|npx (?:vitest|tsc|playwright)|vitest|tsc\b|mvn\b|gradle|"
                         r"pytest|go (?:test|build|vet)|cargo (?:test|build)|xcodebuild|swift (?:test|build)|monkeyc|"
                         r"just check|make\b)")
# Throwaway probe files mark a debugging loop (seen 2026-10-26 to -28: every stuck episode wrote them, e.g. five
# scratch.probe.test.tsx writes in P-22, ScratchDebugTests in the 3 h P-24.1 barcode hunt, two in P-34.5).
PROBE_FILE = re.compile(r"(?i)/(?:(?:probe|scratch)[^/]*|[^/]*(?:probe|scratch|debug|dump)[^/]*\.(?:test|spec)\.[jt]sx?"
                        r"|(?:probe|scratch|debug)\w*tests?\.java)$")
# A shell command that writes a file (seen 2026-10-29: P-37.4 and P-34.4 appended to RESEARCH.md and PROGRESS.md
# with `cat >> file <<'EOF'`, against the house standard; such edits bypass the edit events LAW tracks).
SHELL_WRITE = re.compile(r"(?:\bcat\b[^|;&]*>>?\s*\S+[^|;&]*<<|<<-?\s*['\"]?\w+['\"]?[^|;&]*>>?\s*[\w~./-]+|"
                         r"\bsed\s+-i\b|\bperl\s+-\w*i|\btee\s+(?:-a\s+)?[\w~./-]+\s*<<)")
SHELL_WRITE_NUDGE = ("Change files with the edit and write tools, not with shell commands (cat > or >> with a "
                     "heredoc, sed -i, tee). Redo that change with the edit tool if it is not right, then carry on.")
PROBE_LIMIT = 2  # probe writes in one session before LAW calls time
# Writers loop on cosmetic details through numbered test files or files in a temp folder (seen 2026-11-23: a
# one-page checklist PDF was done at minute 13, then 17 test files t1.typ..t17.typ over 80 min chasing a ☐ glyph).
# A scratch build file (Typst, Mermaid, a script) in a temp folder, or t17.typ-style names. A source saved for
# research (.txt, .pdf, .html, .json) is not a probe (2026-11-24: saving four BNM press releases set it off).
PROBE_EXT = r"\.(?:typ|typst|tex|mmd|dot|sh|py|lua|css|md)\b"
DOC_PROBE = re.compile(rf"(?:cat\s*>|tee|✏️ \w+)\s+\S*(?:/(?:tmp|cache/tmp)/\S*{PROBE_EXT}"
                       rf"|(?<![\w.-])(?:t|test|try|tmp)\d+\.\w+)")
DOC_PROBE_LIMIT = 3
DOC_PROBE_NUDGE = ("You are trying variations in test files. Stop: keep the version that already works, put it in "
                   "the deliverable, delete the test files and finish the remaining steps of your plan. A cosmetic "
                   "detail is not worth more tries.")
# Getting around a site that will not serve a page (seen 2026-11-24: DBCT-4 spent 70 min decrypting the AGC law
# database's search API, then crawling web archives and BNM sitemaps, while the Act it needed was already in sources/).
# A plain fetch with a browser user agent is normal research and does not count.
WEB_DIG = re.compile(r"""web\.archive\.org|archive\.org/wayback|\bcdx\b|sitemap|require\(\s*["']crypto["']|"""
                     r"""[Dd]ecipher|[Dd]ecrypt|responseCrypto|\s(?:-e|--referer)\s+["']?https?://""")
WEB_DIG_LIMIT = 3
WEB_DIG_NUDGE = ("Stop trying to get around websites (decrypting a site's API, web archives, sitemap crawls, faked "
                 "referers). Work from what you already have: the files in sources/ and the pages that open normally. "
                 "Write your findings now. A fact you could not get from an official page that opens goes in as "
                 "\"owner to confirm: <the fact and where it should be>\", not as more fetching.")
# The same command or read again and again with nothing in between (seen 2026-11-25: the editor ran one rg 94 times in
# 12 minutes, each step 6 s). Shell commands of any role but the coder (whose re-reads and lookups have their
# own guards); counted only when the identical command repeats back to back.
REPEAT_LIMIT = 6
REPEAT_NUDGES = 3  # then a repeat counts as a strike, like a stall
REPEAT_HEAD = "You have run the same thing"
REPEAT_NUDGE = (REPEAT_HEAD + " {times} times in a row: {action}. It gives the same result every time. Use the "
                "result you have (no match is an answer too), go on to the next step, and end with your report.")
# Going round in circles, any role (seen 2026-12-03: the proposal reviewer read proposal.md and research.md, compacted,
# and read them again, 53 times in 3 h; no guard watched a session that saves no files, and no one was told). Its
# last LOOP_WINDOW actions are at most LOOP_DISTINCT different ones, none an edit, over at least LOOP_MINUTES. The
# agent is told at once, and Tony sends the owner a lead note to approve (ADR-0026); after LOOP_NUDGES it is a strike.
# Replayed on 202 real sessions (2026-11-19 to 12-03): fires on the five known re-read loops (this review and four
# chapter reviews, 12-53 compactions each) and on none of the others; 12 actions / 3 kinds missed two of the five.
LOOP_WINDOW = 16
LOOP_DISTINCT = 4
LOOP_MINUTES = 15
LOOP_NUDGES = 3
LOOP_HEAD = "You are going round in circles"
LOOP_NUDGE = (LOOP_HEAD + ": your last {n} actions over {minutes} min were only these, again and again:\n{actions}\n"
              "Your memory was probably summarised, so you started over. Do not read them again. Write down what you "
              "have found so far, check what is left by searching (`rg -n \"<words>\" <path>`, a part at a time), and "
              "finish this step with its answer.")
LOOP_NOTE = ("Stop re-reading the same files: they do not fit in your memory, so each read pushes out the last. Write "
             "down what you have found so far, check what is left by searching for the exact words you need, and "
             "finish the step with its answer.")


def loop_in(window: list[tuple[float, str]]) -> str | None:
    """The loop nudge if `window` (time, action summary) is a full window of a few repeated actions, with no edit,
    spanning LOOP_MINUTES or more; else None."""
    if len(window) < LOOP_WINDOW:
        return None
    actions = {s for _, s in window}
    minutes = (window[-1][0] - window[0][0]) / 60
    if len(actions) > LOOP_DISTINCT or minutes < LOOP_MINUTES or any(s.startswith("✏️") for s in actions):
        return None
    return LOOP_NUDGE.format(n=len(window), minutes=f"{minutes:.0f}", actions="\n".join(f"- {s}" for s in sorted(
        actions)))


def step_label(payload: dict[str, Any], kind: str) -> str:
    """A pipeline step's name for the owner when it has no ticket, e.g. "review (proposal.fixrules)"."""
    name = kind.removeprefix("task_").replace("_", " ")
    return f"{name} ({payload['spec_ref']})" if payload.get("spec_ref") else name
# A writing ticket paging through the raw sources again instead of writing from .law/RESEARCH.md (seen 2026-11-24:
# DBCT-9 spent 25 min in sed ranges of the framework, the FAQ and the IFSA, all already recorded with their quotes).
SOURCE_READ_LIMIT = 15  # reads or searches of sources/ since the writer last saved anything
RESEARCH_TICKET = re.compile(r"^\S+\s+research\b", re.IGNORECASE)
SOURCE_READ_NUDGE = ("You have read the sources {reads} times without saving anything. The facts for this section are "
                     "in .law/RESEARCH.md with their quotes: write the section now from those entries, and open "
                     "sources/ again only to look up one specific fact the notes lack (search for it, read a few "
                     "lines).")
WRAP_MINUTES = 45  # a one-off document task (not a project ticket) past this is polishing
WRAP_NUDGE = ("You have worked {minutes} minutes on this task. Finish now with what works: complete the deliverable, "
              "check it once, deliver it and stop. Note anything left as \"could improve: ...\" in your answer.")
PROBE_NUDGE = ("You are writing probe files to debug one problem. Time-box it now: if this approach has not worked "
               "after about 30 minutes or 3 attempts, take the simplest fallback that meets the ticket (a check of "
               "what the code depends on instead of a test the environment cannot run, the nearest passing example, "
               "or a smaller acceptance), write \"owner to confirm: <what and why>\" in .law/PROGRESS.md, delete the "
               "probe files, run the checks and commit.")
RUN_CHECKS_NUDGE = ("You have changed many files without running the build or tests. Run them now (the project's "
                    "build, type check and tests) and let the output guide your next change.")
CODE_FILE = re.compile(r"\.(?:java|kt|kts|scala|ts|tsx|js|jsx|mjs|cjs|py|go|swift|rb|cs|php|rs|sql|vue|svelte)\b")
QA_CODE_NUDGE = ("QA tests the product, not the code: do not read or search the source. Use the requirements, the "
                 "README and the running product (browser, HTTP API, commands), and report what a user sees.")
# QA runs its checks into a log, as the coder does (seen 2026-12-05: HabitSpend's QA ran the full xcodebuild suite onto
# the screen; each run put 10-18K tokens into the 28K-token QA model, which compacted and ran the suite again, three
# times in an hour with no bug filed).
QA_TASK = """Test {name} version {version}, the product in {folder}, as an independent user would.

Requirements: {folder}/.law/PROMPT.md (the brief), {folder}/{spec_file} (its acceptance criteria) and every feature
or change the owner asked for in {folder}/.law/REQUESTS.md (each one is a requirement). How to run it: the README.
The bug list is {folder}/.law/BUGS.md (statuses: open, fixed, verified, reopened).

0. Run the regression pack first: every check in {folder}/qa/ (how to run them is in {folder}/qa/README.md). A
   check that fails is a bug: reopen its bug, or file a new one.
1. Retest: for every bug that is open, fixed or reopened, repeat its steps. Set its status word in the heading to
   verified if it is gone, or reopened if it is still there, and add a line "Retest <date>: <result>".
2. Then test every requirement and acceptance criterion, and the edges a user hits, on the running product with the
   data already in it as well as your own test data. For each new bug append:
   ## BUG-<next number> · open · QA · {now}
   <one-line title of what goes wrong> [est <time to fix>]
   Severity: blocker (a core requirement fails) | major (a requirement works wrongly) | minor (cosmetic, or an edge
   with a workaround)
   Steps: ... Expected: ... Actual: ... Evidence: <output, status code, or a screenshot path under $TMPDIR>
   [est …] is your honest wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun
   the checks, in m or h (e.g. [est 15m], [est 1.5h]); the board's countdown uses it.
3. Keep the pack: save every check you ran as a script in {folder}/qa/ (named after the requirement or the bug it
   covers) and keep {folder}/qa/README.md saying how to run them all with one command. Checks drive the running
   product only (browser, HTTP, commands), never the source.
Run every test command or check into a log, never onto the screen: `<command> > $TMPDIR/qa.log 2>&1; echo rc=$?;
tail -n 30 $TMPDIR/qa.log`, then search the log (`rg -n "error|fail" $TMPDIR/qa.log | head -40`) instead of reading
all of it. A full test run's output fills your memory and you lose your place.
4. Reply with JSON only: {{"tested": ["<requirement>: pass|fail"], "summary": "<one sentence>"}}"""


EDITOR_TASK = """Check {name} version {version}, the document in {folder}, as its independent editor and fact-checker.

Requirements: {folder}/.law/PROMPT.md (the brief), {folder}/{spec_file} (the agreed outline), {folder}/.law/STYLE.md
and every change the owner asked for in {folder}/.law/REQUESTS.md. The findings list is {folder}/.law/BUGS.md
(statuses: open, fixed, verified, reopened).

1. Retest: for every finding that is open, fixed or reopened, check it again. Set its status word in the heading to
   verified if it is resolved, or reopened if not, and add a line "Retest <date>: <result>".
2. Run {folder}/.law/check.sh (it builds the PDF and HTML). A failure is a finding.
3. Fact-check every chapter: open the cited source of each factual statement, figure, date and regulation reference
   (the saved copy in {folder}/sources/ when .law/RESEARCH.md names one, else the link) and confirm it: a quote
   must appear in the source as written; check terms and numbers agree across chapters and with the glossary, and
   that every part of the outline and every owner request is covered.
   Read it as someone meeting the document for the first time: each term, product, acronym or idea a newcomer would
   need is explained where it first appears (search the whole document in reading order with `rg -n -i -w`), or
   points to where it is. An unexplained first use, an explanation that comes only later, or a topic with no link to
   what came before is a finding (Severity: major). Run `python3 tools/verify.py --all` when the document has the
   book kit, and read it as each reader .law/STYLE.md names ("Readers and voice"); a reader it fails is a finding.
   For each new finding append:
   ## BUG-<next number> · open · editor · {now}
   <one-line title of what is wrong> [est <time to fix>]
   Severity: blocker | major | minor
   Where: <file, section, page>  Evidence: <the source's words or the command output>  Correct: <what it should say>
   [est …] is your honest wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun
   the checks, in m or h (e.g. [est 15m], [est 1.5h]); the board's countdown uses it.
4. Reply with JSON only: {{"tested": ["<chapter or check>: pass|fail"], "summary": "<one sentence>"}}"""
# The whole-document fact-check overflowed the editor's context (seen 2026-11-24: 7,600 words and a 77 KB
# RESEARCH.md; it compacted, re-read both and started over every 6 minutes for 70 minutes, with no finding). So a
# document with chapter files is checked in small units: one session per section, given its text and footnotes, that
# looks facts up by searching; and one session for what spans the document (retests, build, coverage).
EDITOR_WHOLE = """Check {name} version {version}, the document in {folder}, as its independent editor. Other sessions
fact-check each section; this one checks what spans the whole document. Do not fact-check sections here.

Requirements: {folder}/.law/PROMPT.md (the brief), {folder}/{spec_file} (the agreed outline) and every change the owner
asked for in {folder}/.law/REQUESTS.md. The findings list is {folder}/.law/BUGS.md (statuses: open, fixed, verified,
reopened). The document's headings, in order:
{headings}

LAW's read tool will not open the chapter files, .law/RESEARCH.md or sources/ whole (they would fill your memory):
search them with `rg -n -C 3 "<words>" <path>`, and end a broad search with `| head -40`.

1. Retest: for every finding that is open, fixed or reopened, check it again (search the chapter for the words it
   names). Set its status word in the heading to verified if it is resolved, or reopened if not, and add a line
   "Retest <date>: <result>".
2. Run {folder}/.law/check.sh (it builds the PDF and HTML). A failure is a finding.
3. Coverage: compare the headings above with the outline and the owner's requests. Every part of the outline and every
   request must be covered; a missing one is a finding.
   Readability: run `python3 {folder}/tools/verify.py --all` from {folder} (the whole book's style and diagram
   checks). Log its problems as findings, grouped one finding per section or per diagram (Severity: major; Where:
   the section; Evidence: the lines it reports; Correct: shorter sentences, fewer dashes, a paraphrase, a Note).
   For each new finding append:
   ## BUG-<next number> · open · editor · {now}
   <one-line title of what is wrong> [est <time to fix>]
   Severity: blocker | major | minor
   Where: <file, section>  Evidence: <what is missing or the command output>  Correct: <what it should be>
   [est …] is your honest wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun
   the checks, in m or h (e.g. [est 15m], [est 1.5h]); the board's countdown uses it.
4. Reply with JSON only: {{"tested": ["retest: pass|fail", "build: pass|fail", "coverage: pass|fail"],
   "summary": "<one sentence>"}}"""
EDITOR_SECTION = """Fact-check one section of {name} version {version}, the document in {folder}, as its independent
editor. This is section {n} of {total}: "{heading}" in {file}. Its text and footnotes are below. LAW's read
tool will not open the chapter files, .law/RESEARCH.md or sources/ whole (they would fill your memory): search them
with `rg` (end a broad search with `| head -40`).

For each factual statement, figure, date and regulation reference in the section:
- find its source: the footnote, and the entry for it in .law/RESEARCH.md (`rg -n "<a few words>" .law/RESEARCH.md`),
  which names the saved copy in sources/;
- confirm it there: search the saved copy for the quoted words or the figure (`rg -n -i "<exact words>" sources/<file>`)
  with a few lines of context (`rg -n -i -C 3`). A quote must appear in the source as written, a figure must
  match, and the claim must say what the source says. A fact with no source is a finding.
Also check that the section follows .law/STYLE.md (search it for the terms you need) and has both layers: a plain
explanation first, then the detail.
Then read it as someone meeting the book for the first time: for each term, product, acronym or idea the section
relies on (the ten or so a newcomer would need; not everyday words), search the whole book in reading order
(`rg -n -i -w --sort path "<term>" book.md chapters/ | head -5`). Did an earlier section explain it, or does this one
when it first appears: what it is and why it comes up here? A first use with no explanation, an explanation that
comes only later, or a topic that appears with no link to what came before is a finding (Severity: major); Correct
says what to explain at the first use, or where to point back to.
Last, read the section as each reader .law/STYLE.md names ("Readers and voice"; search it), asking what that reader
needs from it (a decision-maker: does an "In short" say what is decided and why? an expert: is the subject exact? a
newcomer: can every step be followed?). Each reader the section fails is a finding (Severity: major) that names the
reader, the passage and what would serve them.
For each finding append to {folder}/.law/BUGS.md (read its last lines first for the next number):
   ## BUG-<next number> · open · editor · {now}
   <one-line title of what is wrong> [est <time to fix>]
   Severity: blocker | major | minor
   Where: {file}, "{heading}"  Evidence: <the source's words or what is missing>  Correct: <what it should say>
   [est …] is your honest wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun
   the checks, in m or h (e.g. [est 15m], [est 1.5h]); the board's countdown uses it.
Do not edit the document. Reply with JSON only: {{"tested": ["{heading}: pass|fail"], "summary": "<one sentence>"}}

--- the section ---
{text}
--- its footnotes ---
{notes}"""
SECTION_WORDS_MIN = 150  # a shorter section is checked with the next one
SECTION_HEAD = re.compile(r"^## +(.+?)\s*$", re.MULTILINE)
NOTE_DEF = re.compile(r"^\[\^([^\]]+)\]:.*(?:\n(?: {2,}|\t).*)*", re.MULTILINE)
NOTE_REF = re.compile(r"\[\^([^\]]+)\](?!:)")


def doc_sections(folder: Path) -> list[dict[str, str]]:
    """The units an editor checks: each `## ` section of the chapter files (a chapter's opening goes with its first
    section, a short section with the next one), with the footnote definitions it uses, from any chapter."""
    files = sorted((folder / "chapters").glob("*.md"))
    texts = {f: f.read_text(errors="replace") for f in files}
    notes = {m.group(1): m.group(0).strip() for t in texts.values() for m in NOTE_DEF.finditer(t)}
    out: list[dict[str, str]] = []
    for f, text in texts.items():
        body = NOTE_DEF.sub("", text)
        heads = list(SECTION_HEAD.finditer(body))
        cuts = [0] + [m.start() for m in heads[1:]] + [len(body)] if heads else [0, len(body)]
        pending = ""
        for a, b in itertools.pairwise(cuts):
            part = pending + body[a:b]
            if len(part.split()) < SECTION_WORDS_MIN and b != len(body):
                pending = part
                continue
            pending = ""
            heading = " + ".join(SECTION_HEAD.findall(part)) or f.stem
            used = sorted(set(NOTE_REF.findall(part)), key=lambda k: part.find(f"[^{k}]"))
            out.append({"file": f.relative_to(folder).as_posix(), "heading": heading, "text": part.strip(),
                        "notes": "\n".join(notes.get(k, f"[^{k}]: (not defined anywhere)") for k in used)
                        or "(none)"})
        if pending.strip():
            if out and out[-1]["file"] == f.relative_to(folder).as_posix():
                out[-1]["text"] += "\n\n" + pending.strip()
            else:
                out.append({"file": f.relative_to(folder).as_posix(), "heading": f.stem, "text": pending.strip(),
                            "notes": "(none)"})
    return out


# Files the editor's read tool refuses: the chapter (13K tokens for one chapter), the research notes and the saved
# sources. Above ~23K tokens oMLX stops reusing the judge model's prompt cache and every step re-reads the whole
# session: 110-130 s instead of 6 s (2026-11-25; one section took 2 hours 25 minutes). The editor searches them.
EDITOR_DENY_READ = ("*chapters/*", "*.law/RESEARCH.md", "*sources/*")
# A fix session that stops with listed bugs still open (seen 2026-11-29: fix round 2 fixed 3 of 26 in 1.5 h, then
# ended on "needs your call before I go further"; no one answers inside a pipeline, so QA round 3 spent 5 h retesting
# untouched bugs). The same session is told to decide and go on, while it keeps fixing some and time is left.
FIX_CONTINUES = 3
# Many bugs at once are fixed one at a time (seen 2026-12-06: given 14 design bugs across HabitSpend's screens, the
# coder read 20 files and the proposal without saving anything, and LAW stopped it as researching without code).
ONE_AT_A_TIME_FROM = 3
ONE_AT_A_TIME = ("\n\nWork one bug at a time, in the order listed: read only the files that bug needs, fix it, run "
                 "its test, set it to fixed in .law/BUGS.md, commit, then start the next. Do not read for all of "
                 "them first.")
FIX_CONTINUE = ("No one answers questions during this stage: decide for yourself and go on. Still not fixed: {left}. "
                "Fix every one of them, minor ones included, rerun the checks, and set each heading to fixed with its "
                "Fix line. A finding you are sure is wrong: set it to fixed and give the evidence in the Fix line "
                "(QA retests it).")
PAGES_UNIT = "pages"  # the page check's result, kept with the editor's units for the round
# The rubric reviewer runs on the same 28K-token judge model and read the chapter whole (seen 2026-11-29: a 37,800-word
# chapter; it compacted and re-read the brief, style guide and chapter every 4 minutes for 2 hours until the job's 6 h
# limit, and the retry redid the editor and page check, then looped again). A document's reviewer searches it too.
DOC_REVIEW_READ = ("\n\nLAW's read tool will not open the chapter files, .law/RESEARCH.md or sources/ whole (they "
                   "would fill your memory): search them with `rg -n -C 3 \"<words>\" <path>` (end a broad search with "
                   "`| head -40`), and read .law/BUGS.md for what the editor already found. Do not repeat a refused "
                   "read.")
# Any reviewed document too big for the reviewer's memory is searched the same way (seen 2026-12-03: the proposal
# reviewer read HabitSpend v2's proposal.md, 154 KB or ~40K tokens, whole on the 28K-token judge model; it compacted
# and re-read it every 2-4 min for 3 h). Too big: more than a third of the model's context, at ~4 characters a token.
CHARS_PER_TOKEN = 4
BIG_DOC_SHARE = 3
BIG_DOC_READ = ("\n\nLAW's read tool will not open {files} whole (too big for your memory). Their headings, with line "
                "numbers:\n{headings}\nCheck them by searching: `rg -n -C 3 \"<words>\" <path>` (end a broad search "
                "with `| head -40`), or read one part with `sed -n '<from>,<to>p' <path>`, 120 lines at most at a "
                "time. Note each problem as you find it. Do not repeat a refused read.")


def big_docs(folder: Path, out: str, context: int) -> list[Path]:
    """The Markdown files of a reviewed document (its `out` folder) too big to read whole in `context` tokens."""
    where = folder / out
    limit = context * CHARS_PER_TOKEN // BIG_DOC_SHARE
    return sorted(f for f in where.glob("*.md") if f.is_file() and f.stat().st_size > limit) if out else []


def big_doc_read(folder: Path, files: list[Path]) -> tuple[tuple[str, ...], str]:
    """The read tool's refused patterns for `files`, and the prompt's note with each file's heading map."""
    rels = [f.relative_to(folder).as_posix() for f in files]
    maps = []
    for f, rel in zip(files, rels, strict=True):
        heads = [f"  {n}: {line.strip()}" for n, line in enumerate(f.read_text(errors="replace").splitlines(), 1)
                 if re.match(r"#{1,2}\s", line)]
        maps.append(f"{rel}:\n" + "\n".join(heads[:80]))
    return tuple(f"*{rel}" for rel in rels), BIG_DOC_READ.format(files=", ".join(rels), headings="\n".join(maps))


def section_key(sec: dict[str, str]) -> str:
    """A section unit's identity within a round: its place and its text, so an edited section is checked again."""
    digest = hashlib.sha256(sec["text"].encode()).hexdigest()[:12]
    return f"{sec['file']}#{sec['heading']}#{digest}"


def checked_key(sec: dict[str, str]) -> str:
    """A section's identity across rounds: its text and its footnotes. While both are unchanged, an earlier round's
    fact-check of it still holds (its findings are retested by the whole-document unit every round)."""
    return f"{section_key(sec)}#{hashlib.sha256(sec['notes'].encode()).hexdigest()[:8]}"


def checked_file(cache: Path, folder: Path) -> Path:
    return cache / "review" / f"checked-{hashlib.sha256(str(folder).encode()).hexdigest()[:12]}.json"


def review_progress_file(cache: Path, job_id: str, version: object) -> Path:
    return cache / "review" / f"{job_id}-v{version}.json"


def load_review_progress(file: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(file.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_review_progress(file: Path, done: dict[str, dict[str, Any]]) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(done))
    tmp.replace(file)


def doc_headings(folder: Path) -> str:
    lines = []
    for f in sorted((folder / "chapters").glob("*.md")):
        lines += [f"{f.name}: {ln.strip()}" for ln in f.read_text(errors="replace").splitlines()
                  if re.match(r"#{1,3} ", ln)]
    return "\n".join(lines) or "(no chapter files)"


PAGES_TASK = """Check how {name} version {version}, the document in {folder}, looks on the page: you can see images.

1. Build it with {folder}/.law/check.sh, then render every page of the PDF: `pdftoppm -png -r 50 <pdf> $TMPDIR/p`.
2. Look at every page image. A finding is: a diagram, image, table or code block cut off at a page edge or running
   past the margin; text too small to read; an empty or near-empty page; a missing or broken image; a heading
   alone at the bottom of a page. Check a few HTML pages the same way (a headless browser screenshot).
3. Append each finding to {folder}/.law/BUGS.md:
   ## BUG-<next number> · open · editor · {now}
   <one-line title> [est <time to fix>]  Severity: major (cut, unreadable or missing) | minor (layout)
   Where: <page number and figure or table>  Evidence: <the page image path under $TMPDIR>
   [est …] is your honest wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun
   the checks, in m or h (e.g. [est 15m], [est 1.5h]); the board's countdown uses it.
4. Reply with JSON only: {{"screens": ["page <n>: pass|fail"], "summary": "<one sentence>"}}"""

# A session that stopped before its report (seen 2026-11-25: the editor listed three wrong figures it had confirmed,
# called it "initial evidence gathering" and stopped; a fresh session started the section over and lost them).
REPORT_DUE = ("You stopped before finishing. Do not search further unless one fact is still open. Append every "
              "problem you confirmed to .law/BUGS.md now, in the format the task gave, then reply with the JSON "
              "report the task asked for.")
# Seen 2026-11-27: the editor got the [est …] format and filed six findings without it (its context was compacted
# mid-section), so the board had no time for the fix round. The same session adds them while it still knows the bugs.
ESTIMATE_DUE = ("In .law/BUGS.md, end the title line (the line under the heading) of {ids} with [est …]: your honest "
                "wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun the checks, "
                "in m or h (e.g. [est 15m], [est 1.5h]). Change nothing else in the file, then reply: done.")
QA_NO_REPORT = ("\n\nAn earlier QA session ended without its report, so nothing was verified. Work through the steps "
                "above in order, and end with the JSON report.")
# LAW runs the project's gate once per QA round and hands QA its log (seen 2026-12-05: HabitSpend's QA reran the
# 10-minute xcodebuild suite 5-8 times a round on the 28K-token QA model, compacted each time and ended two rounds
# without a report). QA also writes each result to a file as it goes, so a session that ends early still counts.
QA_GATE = ("\n\nLAW already ran {what} for this round: {result}. Its log: {log}. Step 0 is done: do not run "
           ".law/check.sh, the regression pack or the full test suite again in this round (each run takes minutes and "
           "fills your memory; LAW stops such a run). Search that log (`rg -n \"error|fail\" {log} | head -40`) and "
           "run only single tests (one test class at a time) or your own checks for what you test. A failure in it is "
           "a bug.")
# The commands that rerun what LAW ran for the round: the gate, a regression pack, a whole-suite test run.
QA_RERUN = re.compile(r"^▶ running .*(?:\.law/check\.sh|qa/run_all\.sh|xcodebuild test(?!.*-only-testing))")
QA_RERUN_NUDGE = ("Stop: LAW already ran the gate and the regression pack for this round, and their log is in your "
                  "task. Do not run them or the full test suite again. Search that log, run single test classes "
                  "(-only-testing) or your own checks, write each result to qa/results.md, and finish with the JSON "
                  "report.")
# A QA session that ends its turn on a plan ("I will now run the tests for F-1. I will proceed now.") is told to go on
# in the same session (seen 2026-12-06: HabitSpend's QA round 2 stopped twice that way within minutes, then counted
# as "no test results"; a fresh session started the reading over and stopped the same way).
QA_CONTINUES = 4
QA_CONTINUE = ("Go on now and do the steps you planned yourself; do not stop to announce a plan. LAW already ran the "
               "regression pack for this round (its log is in your task). One requirement at a time: run its checks "
               "(single test classes, into a log), append its line to qa/results.md, and file any bug in "
               ".law/BUGS.md. When every requirement has a line, end with the JSON report.")
# QA is given the spec's requirement list and a round must cover every one (seen 2026-12-06: QA guessed the names,
# called the widget requirement "invalid inputs", and a round with 2 of 13 requirements counted as tested).
REQUIREMENT = re.compile(r"^#{2,4}\s+((?:F|FR|R|REQ|US)-\d+)\b[\s.:—-]*(.+?)\s*$", re.MULTILINE)
QA_REQUIREMENTS = ("\n\nThe requirements, by id, are listed in qa/requirements.md (LAW writes it each round; read "
                   "it again whenever you lose track): test every one, and give each its own line in qa/results.md "
                   "that starts with its id and its title exactly as listed:\n{lines}")
QA_REQUIREMENTS_FILE = "qa/requirements.md"  # survives the session's compaction (seen 2026-12-07: QA lost the list
# and numbered its own: "F-1 Onboarding" for the spec's "F-1 Create and manage a habit")
# QA must give every fixed ticket its verdict (seen 2026-12-07: QA tested all 13 requirements but left the 28 fixed
# tickets "fixed", so none closed and the bugfix run would loop without end). The same session is told which.
QA_VERDICTS = 3
QA_VERDICT_DUE = ("These tickets are fixed but still need your retest: {ids}. For each one, repeat its steps in "
                  ".law/BUGS.md on the running product (or run its test class), then set its status word in the "
                  "heading to verified if it is gone or reopened if it is still there, with a line \"Retest <date>: "
                  "<result>\". Then finish with the JSON report.")
QA_RESULTS = "qa/results.md"
QA_PACK = "qa/run_all.sh"  # the pack's one command, as LAW's QA brief asks for it
QA_RESULTS_NOTE = ("\n\nAs you finish each requirement, append one line to {folder}/" + QA_RESULTS + ": "
                   "`<requirement>: pass|fail - <evidence>`. Your memory may be cut short; this file keeps what you "
                   "verified.")
RESULT_LINE = re.compile(r"^\s*[-*]?\s*(.+?):\s*(pass|fail)\b", re.IGNORECASE)
NO_EVIDENCE = ("QA evidence missing: {what}. Nothing here proves the product works; run QA again and read why the "
               "session ended early.")
# The design review also judges polish, not only likeness to a design (owner 2026-12-06 on HabitSpend's habit form:
# the weekday picker wrapped into three rows of text capsules, unselected days looked like links, "not up to
# standard"; the design said only "multi-select" and no design review ran, as the design lived in the proposal).
DESIGN_TASK = """Check how {name} version {version}, the running product in {folder}, looks: you are the design
reviewer, and you can see images. Design: {design}. Owner's requests: {folder}/.law/REQUESTS.md.

1. Start the product as its README says (it may be running already). List the screens and components the design names.
2. Take a screenshot of every screen, with the product's real data and with one item in each state, and of every form
   and picker: a web product in a headless browser at a phone viewport (390 x 844); an iOS app in the simulator
   (`xcrun simctl io booted screenshot $TMPDIR/<screen>.png`, reaching each screen through the app or its UI tests;
   screenshots the project's UI tests or hand-over already saved count too). Save them under $TMPDIR, then open each
   image and look at it. Open any reference image the same way.
3. Compare what you see with the design, one item at a time: is each screen and component there, and do its layout,
   density, sizes and wording match? Count how many items fit on one screen against the design.
4. Then judge each screen as a demanding product designer would for this platform, design or not: clear hierarchy,
   aligned and evenly spaced elements, consistent sizes, controls that look like what they do and follow the
   platform's own patterns (for example a weekday picker as one row of round single-letter toggles, filled when
   chosen), legible contrast in light and dark mode. Anything a careful user would call unpolished is a bug, with the
   concrete fix.
5. Each screen or component that is missing, clearly different or unpolished is a bug. Append it to
   {folder}/.law/BUGS.md as:
   ## BUG-<next number> · open · QA · {now}
   <one-line title> [est <time to fix>]
   Severity: major (missing or wrong against the design, or clearly unpolished on a main screen) | minor (small
   visual difference)
   Steps: ... Expected: <the design's section, or the concrete fix> Actual: ... Evidence: <the screenshot path>
   [est …] is your honest wall-clock estimate of the time an AI agent on a local model needs to fix it and rerun
   the checks, in m or h (e.g. [est 15m], [est 1.5h]); the board's countdown uses it.
6. Reply with JSON only: {{"screens": ["<screen or component>: pass|fail"], "summary": "<one sentence>"}}"""


DESIGN_SECTION = re.compile(r"^#{1,3}\s+(?:\d+\.?\s+)?(?:design brief|design|ui design|visual design)\b", re.I | re.M)


def design_docs(folder: Path, spec_file: str = "") -> list[str]:
    """The project's design documents and reference images, relative to it; else the spec, when it has a design
    section (seen 2026-12-06: HabitSpend's design brief lived in its proposal, so no design review ran)."""
    root = folder / "docs" / "design"
    if root.is_dir():
        found = (f for f in root.rglob("*") if f.suffix.lower() in {".md", ".png", ".jpg", ".jpeg", ".webp", ".svg"})
        docs = sorted(str(f.relative_to(folder)) for f in found)
        if docs:
            return docs
    spec = folder / spec_file if spec_file else None
    if spec is not None and spec.is_file() and DESIGN_SECTION.search(spec.read_text(errors="replace")):
        return [f"{spec_file} (its design section)"]
    return []


def json_report(reply: str) -> dict[str, Any]:
    found = re.search(r"\{.*\}", reply, re.DOTALL)
    try:
        report = json.loads(found.group(0)) if found else {}
    except json.JSONDecodeError:
        return {}
    return report if isinstance(report, dict) else {}


def qa_pack_kept(folder: Path) -> bool:
    own = {folder / QA_RESULTS, folder / QA_REQUIREMENTS_FILE}  # QA's results and LAW's list are not checks
    return any(f.is_file() and f.name != "README.md" and f not in own for f in (folder / "qa").rglob("*"))


def requirements(folder: Path, spec_file: str) -> list[tuple[str, str]]:
    """The spec's requirement ids and titles, in order (`## F-1 Create and manage a habit — Must`)."""
    try:
        text = (folder / spec_file).read_text(errors="replace")
    except OSError:
        return []
    found: dict[str, str] = {}
    for m in REQUIREMENT.finditer(text):
        found.setdefault(m.group(1), re.sub(r"\s+[—-]\s+(Must|Should|Could|Won't)\b.*$", "", m.group(2)).strip())
    return list(found.items())


def untested(reqs: list[tuple[str, str]], tested: list[str]) -> list[str]:
    """The requirement ids no result line covers: a line counts for an id when it names the id and shares a word
    with the requirement's title (so "F-1 Onboarding" does not count for "F-1 Create and manage a habit")."""
    left = []
    for rid, title in reqs:
        words = {w for w in re.findall(r"[a-z]{4,}", title.lower())}
        lines = [t for t in tested if re.search(rf"(?<![\w-]){re.escape(rid)}(?!\d)", t)]
        if not any(not words or words & set(re.findall(r"[a-z]{4,}", t.lower())) for t in lines):
            left.append(rid)
    return left


def qa_report(reply: str, folder: Path) -> dict[str, Any]:
    """QA's JSON report; when it has no `tested` list (seen 2026-12-06: QA ended with its own JSON shape,
    {"status": "completed", "results": {"requirements_verified": 13, ...}}), the results it wrote to its file."""
    report = json_report(reply)
    if not report.get("tested") and (written := qa_results(folder)):
        summary = report.get("summary") or f"{len(written)} results from {QA_RESULTS}"
        report = {**report, "tested": written, "summary": summary}
    return report


def qa_results(folder: Path) -> list[str]:
    """The results QA wrote to its file this round (`<requirement>: pass|fail`)."""
    try:
        text = (folder / QA_RESULTS).read_text(errors="replace")
    except OSError:
        return []
    out: dict[str, str] = {}  # one result per requirement: a re-test replaces the earlier line
    for line in text.splitlines():
        if "|" in line:  # a table row, with or without its outer pipes (seen 2026-12-06: "F-1 | ... | PASSED | ...")
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            verdict = next((c.lower() for c in cells if c.lower() in {"pass", "fail", "passed", "failed"}), None)
            if verdict and cells and not set(cells[0]) <= set("-: "):
                name = " ".join(c for c in cells[:2] if c.lower() != verdict)
                out[name.split(" ", 1)[0] if re.match(r"[A-Z]+-\d+\b", name) else name] = \
                    f"{name}: {verdict.removesuffix('ed')}"
        elif m := RESULT_LINE.match(line):
            out[m.group(1).strip()] = f"{m.group(1).strip()}: {m.group(2).lower()}"
    return list(out.values())


def gate_summary(output: str, rc: int, limit: int = 30) -> str:
    """The gate's result for QA: its exit code and the lines that say what failed or how many tests ran."""
    keep = [line.strip() for line in output.splitlines()
            if re.search(r"(?i)\b(failed|error:|executed \d+ tests?|tests? (passed|failed)|FAIL|PASS:)", line)
            and "debugger version" not in line]
    head = "it passed" if rc == 0 else f"it FAILED (exit {rc})"
    return head + (": " + " | ".join(keep[-limit:]) if keep else "")


def reads_product_code(summary: str, project: Path) -> bool:
    """QA opening or searching the product's source: it tests behaviour, so it must not look (scratch scripts in
    $TMPDIR are its own)."""
    s = summary.replace("~", str(Path.home()))
    if "cache/tmp" in s or "$TMPDIR" in s or "/.law/" in s or f"{project}/qa/" in s or re.search(r"(?:^|\s)qa/", s):
        return False  # its scratch files, the bug list and its own regression pack
    if summary.startswith("📖"):
        return str(project) in s and bool(CODE_FILE.search(s))
    if summary.startswith("🔎"):
        return bool(CODE_FILE.search(s)) or "src/" in s
    if summary.startswith("▶"):
        reads = re.search(r"(?:^|[\s;&|(])(?:cat|head|tail|less|more|sed|awk|rg|grep|find)\s", s)
        return bool(reads) and (bool(CODE_FILE.search(s)) or "/src/" in s or " src/" in s)
    return False


LAW_INTERNALS_NUDGE = ("Do not read LAW's own source code or its state folder (it holds secrets). Software you build "
                       "uses only LAW's supported interfaces, listed here:")


def is_library_dig(command: str) -> bool:
    """A command that inspects library internals: decompilers, jar listings, a search for library jars anywhere,
    the Maven/Gradle caches' jars, or reading node_modules, the Go module cache or the Xcode SDK. The project's
    own build output (target/, build/) is not a library."""
    c = command.lower()
    if re.search(r"\bjavap\b|\bjar\s+-?t|\bcfr\b|\bprocyon\b|\bfernflower\b", c):
        return True
    # `.ja` at the very end: the progress summary cuts commands at 140 characters.
    if re.search(r"\bfind\b[^|;&]*-i?name\s+\S*\.ja(?:r\b|\S?$)", c) or "localrepository" in c:
        return True
    # Reading installed packages or the SDK to learn an API (cleanup such as `rm -rf node_modules` is not reading).
    # (an inline script loading a package's internals counts too: seen 2026-10-27, an hour of `node -e
    # "require('.../node_modules/@zxing/library')"` probing a decoder in two Pantry tickets)
    reads = re.search(r"(?:^|[\s;&|(])(?:find|grep|rg|cat|head|tail|less|sed|awk|ls)\s|\bnode\s+-e\b|"
                      r"\bpython3?\s+-c\b|\brequire\(", c)
    internals = re.search(r"node_modules/|/pkg/mod/|gomodcache|\.swiftinterface|\.platform/developer/sdks/|"
                          r"\.build/checkouts/", c)
    if reads and internals and not re.search(r"node_modules/\.bin/", c):
        return True
    # Fetching a library's source from its repository (seen: an hour in Tomcat's SSLUtilBase.java, 2026-10-25).
    if re.search(r"raw\.githubusercontent\.com/|api\.github\.com/repos/|github\.com/[^\s/]+/[^\s/]+/blob/", c):
        return True
    in_cache = any(k in c for k in (".m2/", "cache/m2", "m2/repository", ".gradle/caches", "cache/gradle"))
    return in_cache and any(k in c for k in (".jar", ".ja\"", "unzip", "find ", "ls ", "javap"))
LIB_NUDGE = ("Stop reading library internals (jars, library source, node_modules, the Go module cache, the Xcode SDK). "
             "When a library rejects your config, first check what it supports in its reference docs. To learn a "
             "library or SDK API run `law api <name> [member]` in the project (Java, Go, TypeScript/JavaScript, "
             "Swift, Monkey C): it prints the real signatures, or the closest real names when the one you used "
             "does not exist. Use only what it shows, compile, and let the test output guide you. Check "
             ".law/PROGRESS.md for notes, then continue the current ticket.")
# Looking up API after API without writing anything (seen 2026-10-21: LC-3 ran 20+ law api lookups over 1h40m,
# each followed by 10-20 min of planning, and wrote no code). After LOOKUP_LIMIT lookups since the last saved file
# the agent is told to write the code with what it has.
LOOKUP_LIMIT = 6
LOOKUP_NUDGE = ("You have looked up enough APIs. Write the code for the current ticket now, using what the lookups "
                "showed. Then compile and run the tests, and look up only a symbol the compiler reports as wrong. "
                "Small steps: write one file, build, fix, continue.")
DOC_ROLES = {"writer", "researcher", "designer", "analyst", "architect"}
# A code ticket in a document project (a book's Go service, its Java client) runs as the coder, with the book's rules
# still in its brief: as the writer, such tickets took ~3 h each (DBTC-8, DBTC-16) and DBTC-22.1 wrote no code in 2.5 h,
# planning in long replies, re-reading after each compaction and nudged to "write the next section of the document"
# (2026-11-26). The coder's guards are made for code: draft in the file, run the build, the lookup budget.
CODE_TICKET = re.compile(r"\b(?:compil\w*|tests? pass\w*|code/|the code\b|(?:Go|Java|Python|Kotlin|TypeScript|Rust)\b"
                         r"[^()]{0,40}\b(?:service|client|job|app|module|library|cli)\b|mvn |go test|gradle)",
                         re.IGNORECASE)
TEXT_TICKET = re.compile(r"\b(?:prose|chapter subsection|research|recipe|failure modes|diagram|decision record|"
                         r"cross-check|metadata|cover art)\b", re.IGNORECASE)


ROLE_TAG = re.compile(r"\[role[:\s]+([a-z_]+)\]", re.IGNORECASE)


def ticket_role(role: str, ticket: str | None, known: frozenset[str] | set[str] | None = None) -> str:
    """The role for one ticket. A plan can name it, `[role <name>]` (a user guide in a software project for the
    writer, a visual for the designer, a market study for the analyst); otherwise the stage's role, except that a
    writer's code ticket goes to the coder."""
    if not ticket:
        return role
    tagged = ROLE_TAG.search(ticket)
    if tagged and (known is None or tagged.group(1).lower() in known):
        return tagged.group(1).lower()
    if role != "writer":
        return role
    title = re.split(r"\(acceptance", ticket, maxsplit=1, flags=re.IGNORECASE)[0]
    if TEXT_TICKET.search(title):
        return role
    return "coder" if CODE_TICKET.search(ticket) else role


def made_progress(output: str, is_work: Callable[[str], bool] | None = None) -> bool:
    """Whether an agent run did work (by default: saved any file) before it was stopped."""
    return any((is_work or is_file_change)(line) for line in output.splitlines())


def is_file_change(line: str) -> bool:
    """Progress for the stall guard: a file written, or a page fetched (research agents read before they write)."""
    summary = describe_opencode_line(line)
    return summary is not None and summary.startswith(("✏️", "🌐"))


def is_code_change(line: str) -> bool:
    """Progress for a ticket session's stall guard: a project file written. Editing LAW's plan or notes is not
    (seen 2026-10-28: a P-37.1 session rewrote its to-do list in PLAN.md after a stall nudge and read on, an hour
    without code)."""
    return is_file_change(line) and not in_law_folder(describe_opencode_line(line) or "")


def in_law_folder(summary: str) -> bool:
    """The progress line names a file in the project's LAW folder (absolute path, or relative as OpenCode 2 writes)."""
    return re.search(rf"(?:^|[\s/]){re.escape(FOLDER)}/", summary) is not None


def session_id(output: str) -> str | None:
    """The OpenCode session id from `--format json` output (the last one seen)."""
    found = None
    for line in output.splitlines():
        if line.startswith("{"):
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            found = ev.get("sessionID") or (ev.get("part") or {}).get("sessionID") or found
    return found


def parse_opencode_events(output: str) -> str:
    """Extract the final assistant text from `opencode run --format json` output."""
    texts: list[str] = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
    return texts[-1].strip() if texts else output[-4000:].strip()


def agent_env(rt: Runtime, role: str, effort: str | None = None) -> dict[str, str]:
    """Role config plus XDG dirs so OpenCode keeps its sessions, cache and state under ~/LAW, not ~/.local.
    `effort` picks the role's config with that thinking level (a project's `thinking`), when it exists."""
    base = rt.paths.data / "opencode"
    cache = rt.paths.cache
    config = rt.paths.config / f"opencode-{role}.json"
    if effort and (rt.paths.config / f"opencode-{role}-{effort}.json").exists():
        config = rt.paths.config / f"opencode-{role}-{effort}.json"
    return {"OPENCODE_CONFIG": str(config),
            "XDG_DATA_HOME": str(base / "data"), "XDG_STATE_HOME": str(base / "state"),
            "XDG_CACHE_HOME": str(cache / "opencode"),
            # build-tool caches the agents fill (measured: ~/.m2 and ~/.npm grew during one Java/Angular build)
            "npm_config_cache": str(cache / "npm"), "MAVEN_OPTS": f"-Dmaven.repo.local={cache / 'm2'}",
            "GRADLE_USER_HOME": str(cache / "gradle"), "PIP_CACHE_DIR": str(cache / "pip"),
            "UV_CACHE_DIR": str(cache / "uv"),
            # LAW's one Colima VM; agent shells skip the login profile, so `colima start` made a second VM in
            # ~/.colima (2026-10-25, Pantry environment stage)
            "COLIMA_HOME": str(rt.paths.home / "colima"),
            # docker talks to that VM even when the shared "colima" context is gone (`colima stop` on another
            # instance removes it)
            "DOCKER_HOST": f"unix://{rt.paths.home / 'colima' / 'default' / 'docker.sock'}",
            # Testcontainers mounts the socket into its Ryuk container: the path inside the Colima VM, not the host's
            "TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE": "/var/run/docker.sock",
            # a `law` command run inside an agent session files its job as source "agent", not "cli": the owner
            # is not pinged for an agent's own searches (seen 2026-11-26: dozens of Started/Done messages, Telegram
            # flood control, and a Retry offered for an agent's empty search)
            "LAW_AGENT": role}


WHOLE_FILE_TOOLS = ("cat", "head", "tail", "less", "more", "nl", "bat")


def read_limits(role: str, deny: tuple[str, ...]) -> dict[str, str]:
    """OpenCode config merged over the role's (OPENCODE_CONFIG_CONTENT): its read tool refuses these patterns. The
    rule sits on the role's agent: a top-level one lost to the agent's own defaults (seen 2026-11-25: the editor
    still read the chapter)."""
    if not deny:
        return {}
    # the shell's whole-file readers too (seen 2026-11-25: refused the read tool, the editor ran `cat` on the chapter)
    shell = {f"{lead}{tool} {pattern}": "deny" for pattern in deny for tool in WHOLE_FILE_TOOLS for lead in ("", "* ")}
    rule = {"read": {"*": "allow", **dict.fromkeys(deny, "deny")}, "bash": {"*": "allow", **shell}}
    return {"OPENCODE_CONFIG_CONTENT": json.dumps({"agent": {role: {"permission": rule}}})}


_lead_tasks: set[asyncio.Task[None]] = set()


def make_handlers(rt: Runtime) -> dict[str, Any]:
    async def search(ctx: Context) -> Outcome:
        query = str(ctx.job.payload.get("query") or "").strip()
        if not query:
            raise Fatal("nothing to search for: give the words to search, e.g. law search postgres isolation levels")
        try:
            hits = await searx(rt, query, int(ctx.job.payload.get("limit", 8)))
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:  # the search engine refused the query: a retry repeats it
                raise Fatal(f"the search engine refused this query ({exc.response.status_code})") from exc
            raise
        except web.SearchUnavailable as exc:  # an agent's shell sees the reason, not an empty list
            raise Fatal(str(exc)) from exc
        return Done({"results": hits})

    async def model_generating() -> bool:
        """The model server is producing tokens right now (oMLX's active requests)."""
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(f"http://127.0.0.1:{rt.reg.ports.llm_internal}/api/status")
                return int(r.json().get("active_requests", 0)) > 0
        except (httpx.HTTPError, ValueError):
            return False

    async def _agent(ctx: Context, role: str, prompt: str, workdir: Path, **kw: Any) -> str:
        """Run one OpenCode agent (`_agent_session`), then stop any process it left running in the project
        (law.leftovers: detached, started during the session, working inside `workdir`)."""
        began = time.time()
        try:
            return await _agent_session(ctx, role, prompt, workdir, **kw)
        finally:
            for line in await asyncio.to_thread(leftovers.stop, workdir, began):
                await ctx.progress(f"🧹 stopped a process the agent left running: {line[:100]}")

    async def _agent_session(ctx: Context, role: str, prompt: str, workdir: Path, *, writes: bool = True,
                             memory: ProjectMemory | None = None, timeout_s: float | None = None,
                             finished: Callable[[], bool] | None = None, ticket: str | None = None,
                             deny_read: tuple[str, ...] = (), session: str | None = None,
                             sessions: list[str] | None = None) -> str:
        """Run one OpenCode agent. A writing agent that stalls (no file change for STALL_MINUTES) is stopped and
        its session resumed with a nudge to build and fix. With project memory, the session is recorded in
        `.law/session.json`, and a job that restarts (e.g. after a worker restart) resumes that session.
        `deny_read` are file patterns OpenCode's read tool refuses in this session (search still finds them).
        `session` continues that OpenCode session with `prompt`; `sessions` collects the id of the session run."""
        rt.roles.get(role)  # validate
        model = f"law/{rt.model_id(role)}"
        stall_min = float(ctx.job.payload.get("stall_min", STALL_MINUTES))
        base = ["opencode", "run", "--agent", role, "-m", model, "--format", "json", "--dir", str(workdir)]
        resumed = memory.session_for(ctx.job.id) if memory else None
        if resumed:
            await ctx.progress(f"{role} agent resuming its interrupted session in {workdir}")
            section = ctx.job.payload.get("section")
            again = (f"Your previous session was interrupted. Finish section \"{section['heading']}\" in "
                     f"{section['file']} (append it if it is missing; do not repeat it if it is there), then stop. "
                     f"LAW tracks the sections: do not edit {FOLDER}/PLAN.md or {FOLDER}/PROGRESS.md.") if section \
                else (memory.resume_prompt() if memory else "")
            cmd = [*base, "--session", resumed, again]
        elif session:
            cmd = [*base, "--session", session, prompt]
        else:
            await ctx.progress(f"{role} agent working in {workdir}")
            cmd = [*base, prompt]

        started = time.time()
        # one deadline for the whole session: a nudge resumes it in a new run, which must not restart the clock
        deadline = time.monotonic() + (timeout_s or float(ctx.job.payload.get("timeout_s", 4 * 3600)))
        edits: list[str] = []
        recent: list[str] = []  # LAW's summaries of the agent's actions: what the lead step reads

        seen_sid: list[str] = []  # this call's OpenCode session, for continuing it after a hiccup

        def describe(line: str) -> str | None:
            if line.startswith('{"') and (sid := session_id(line)):
                if not seen_sid or seen_sid[-1] != sid:
                    seen_sid.append(sid)
                if memory is not None:
                    memory.save_session(ctx.job.id, role, sid)
            summary = describe_opencode_line(line)
            if summary and summary.startswith("✏️"):
                edits.append(summary.split(" ", 2)[-1])
            if summary:
                recent.append(f"{time.strftime('%H:%M')} {summary}")
                del recent[:-200]
            return summary

        digs = lookups = blind_edits = reads = probes = source_reads = 0
        writing = ticket is not None and not RESEARCH_TICKET.match(ticket)
        told_law = told_probe = told_shell_write = told_wrap = False
        opened: dict[str, int] = {}  # file -> times read since it was last edited

        last_action, repeats = "", 0
        window: list[tuple[float, str]] = []  # the last LOOP_WINDOW actions, for the loop watch
        # where the owner's notes arrive: the session's project memory, or (a read-only step of a project, such as a
        # review) the project's, so an approved lead note reaches every agent
        notes_from = memory or (ProjectMemory(workdir) if ctx.job.payload.get("project") else None)

        def steer(summary: str) -> str | None:
            nonlocal digs, lookups, blind_edits, reads, probes, source_reads, last_action, repeats
            nonlocal told_law, told_probe, told_shell_write, told_wrap
            if finished is not None and finished():
                return TICKET_DONE
            window.append((time.time(), summary))
            del window[:-LOOP_WINDOW]
            if (looping := loop_in(window)) is not None:
                window.clear()
                return looping
            if role != "coder" and summary.startswith("▶"):  # a coder's repeats have their own guards
                repeats = repeats + 1 if summary == last_action else 1
                last_action = summary
                if repeats >= REPEAT_LIMIT:
                    repeats = 0
                    return REPEAT_NUDGE.format(times=REPEAT_LIMIT, action=summary.split(" ", 1)[-1][:200])
            elif summary:
                last_action, repeats = "", 0
            # a handover writer only documents: a change request waits for an agent that can build it (seen 2026-10-30:
            # the owner's icon and photo requests became "known limitations" in the handover document)
            holds_notes = ctx.job.payload.get("spec_ref") == "project.handover"
            note = notes_from.take_notes() if notes_from is not None and not holds_notes else None
            if note:
                return OWNER_NOTE.format(note=note)
            if role == "qa" and reads_product_code(summary, workdir):
                return QA_CODE_NUDGE
            if role == "qa" and "LAW already ran" in prompt and QA_RERUN.match(summary):
                return QA_RERUN_NUDGE
            if not told_law and reads_law_internals(summary, rt.paths.repo, rt.paths.home):
                told_law = True
                from law.handlers.project import law_services

                return LAW_INTERNALS_NUDGE + law_services()
            if role in DOC_ROLES:
                if not told_wrap and not ctx.job.payload.get("project") and time.time() - started > WRAP_MINUTES * 60:
                    told_wrap = True
                    return WRAP_NUDGE.format(minutes=int((time.time() - started) // 60))
                if summary.startswith("✏️"):
                    source_reads = 0
                elif writing and summary.startswith(("▶", "📖")) and "sources/" in summary:
                    source_reads += 1
                    if source_reads >= SOURCE_READ_LIMIT:
                        reads_then, source_reads = source_reads, 0
                        return SOURCE_READ_NUDGE.format(reads=reads_then)
                if summary.startswith("▶") and WEB_DIG.search(summary):
                    digs += 1
                    if digs % WEB_DIG_LIMIT == 0:
                        return WEB_DIG_NUDGE
                if DOC_PROBE.search(summary):
                    probes += 1
                    if probes % DOC_PROBE_LIMIT == 0:  # again every few: one reminder was not enough on 2026-11-23
                        return DOC_PROBE_NUDGE
                return None
            if role != "coder":
                return None
            if summary.startswith("▶") and RUNS_CHECKS.search(summary):
                blind_edits = 0
            if summary.startswith("▶") and not told_shell_write and SHELL_WRITE.search(summary):
                told_shell_write = True
                return SHELL_WRITE_NUDGE
            # LAW's plan and notes are reread by design (seen 2026-10-28: the split nudge sent a P-34 session to
            # PLAN.md, and its third open of the plan cut the split off with "write the change")
            if summary.startswith("📖") and not in_law_folder(summary):
                name = summary.split(" ", 2)[-1].strip()
                opened[name] = opened.get(name, 0) + 1
                if opened[name] >= REREAD_LIMIT and role == "coder":
                    times, opened[name] = opened[name], 0
                    return REREAD_NUDGE.format(name=name.rsplit("/", 1)[-1], times=times)
            if summary.startswith(("📖", "🔎")):
                reads += 1
                if reads >= READ_LIMIT:
                    reads = 0
                    return READ_NUDGE
            if summary.startswith("✏️ writing") and PROBE_FILE.search(summary.split(" ", 2)[-1].strip()):
                probes += 1
                if probes >= PROBE_LIMIT and not told_probe:
                    told_probe = True
                    return PROBE_NUDGE
            if summary.startswith("✏️"):
                reads = 0
                opened.pop(summary.split(" ", 2)[-1].strip(), None)
                blind_edits += 1
                if blind_edits >= BLIND_EDIT_LIMIT:
                    blind_edits = 0
                    return RUN_CHECKS_NUDGE
                digs = lookups = 0
                return None
            if summary.startswith("▶") and is_library_dig(summary):
                digs += 1
                if digs >= LIB_DIG_LIMIT:
                    digs = 0
                    return LIB_NUDGE
            if summary.startswith("▶"):
                lookups += summary.count("law api ")
                if lookups >= LOOKUP_LIMIT:
                    lookups = 0
                    return LOOKUP_NUDGE
            return None

        # Interventions in a row without progress: an agent that saved files since the last nudge earned a fresh
        # budget (one stage runs a whole milestone for hours; seen 2026-10-21: two tickets committed between
        # nudges, then the fourth nudge failed the pipeline).
        strikes = qa_reminders = locked = fresh = repeat_nudges = busy = hiccups = loops = 0
        code_only = finished is not None and role not in DOC_ROLES  # a coder's ticket: only code counts as work
        work = is_code_change if code_only else is_file_change
        while True:
            try:
                # the project's "thinking" is how hard the coder thinks; other roles keep their own tuned level
                # (seen 2026-11-27: the writer, tuned to low, ran at the template's medium: ~6 of a ticket's 9.5 h
                # were thinking)
                effort = ctx.job.payload.get("effort") if role == "coder" else None
                env = {**agent_env(rt, role, effort), **project_env(workdir),
                       **read_limits(role, deny_read)}
                out = await run_cmd(ctx, cmd, cwd=workdir, env=env, describe=describe,
                                    timeout_s=max(1.0, deadline - time.monotonic()),
                                    stall_s=(stall_min if writes else REVIEW_STALL_MINUTES) * 60
                                    if stall_min > 0 else None,
                                    is_work=work if writes else (lambda line: describe_opencode_line(line) is not None),
                                    alive=model_generating,
                                    changed_since=lambda since: changed_since(workdir, since, code_only=code_only),
                                    steer=steer)
                answer_text = parse_opencode_events(out)
                if sessions is not None and (sid := session_id(out)):
                    sessions.append(sid)
                if memory is not None and writes and memory.ensure_progress(started, role, answer_text, edits):
                    await ctx.progress("📝 recorded this step in .law/PROGRESS.md (the agent had not)")
                return answer_text
            except Fatal as exc:
                # OpenCode's own SQLite store can still be locked by the previous session closing (seen 2026-10-29:
                # stage 13 started one second after stage 12's agent exited, OpenCode quit with "database is
                # locked" and the whole Pantry pipeline failed). That is transient: wait and start again.
                if (MEMORY_BUSY in str(exc) and busy < len(MEMORY_BUSY_WAITS_S)
                        and MEMORY_BUSY_WAITS_S[busy] < deadline - time.monotonic()):
                    wait = MEMORY_BUSY_WAITS_S[busy]
                    busy += 1
                    await ctx.progress(f"⏳ the model server's memory was full (another request at the same time): "
                                       f"continuing in {wait} s")
                    await asyncio.sleep(wait)
                    if memory is not None and (sid := memory.session_for(ctx.job.id)):
                        cmd = [*base, "--session", sid, MEMORY_BUSY_RESUME]
                    continue
                if any(h in str(exc) for h in SESSION_HICCUPS) and hiccups < SESSION_HICCUP_RESUMES and seen_sid:
                    hiccups += 1
                    await ctx.progress("⚠️ OpenCode stopped on a refused or mid-summary tool call: continuing the "
                                       "same session")
                    cmd = [*base, "--session", seen_sid[-1], SESSION_HICCUP_RESUME]
                    continue
                if TOO_BIG in str(exc) and fresh < FRESH_STARTS:
                    fresh += 1
                    await ctx.progress("⚠️ this session grew too big for the model server's memory: starting the "
                                       "task again in a fresh session")
                    cmd = [*base, prompt]
                    continue
                if DB_LOCKED not in str(exc) or locked >= len(DB_LOCKED_WAITS_S):
                    raise
                await ctx.progress(f"⏳ OpenCode's database is busy: retrying in {DB_LOCKED_WAITS_S[locked]} s")
                await asyncio.sleep(DB_LOCKED_WAITS_S[locked])
                locked += 1
                continue
            except Steered as exc:
                sid = session_id(exc.output)
                if exc.message == TICKET_DONE:  # its ticket is ticked: LAW checks and commits it next
                    await ctx.progress("✅ ticket done: ending the session so LAW checks it")
                    return parse_opencode_events(exc.output)
                if exc.message == QA_CODE_NUDGE and sid is not None and qa_reminders < 3:
                    qa_reminders += 1
                    await ctx.progress("⚠️ QA started reading the source: back to testing the product")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message == QA_RERUN_NUDGE and sid is not None and qa_reminders < 3:
                    qa_reminders += 1
                    await ctx.progress("⚠️ QA started the whole test run again: LAW ran it for this round")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message == SHELL_WRITE_NUDGE and sid is not None:  # a reminder of the house standard
                    await ctx.progress("⚠️ edited a file with a shell command: reminding the agent to use the edit tool")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message.startswith("You have read the sources") and sid is not None:  # guidance
                    await ctx.progress("⚠️ re-reading the sources: telling the writer to write from .law/RESEARCH.md")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message.startswith(LOOP_HEAD) and sid is not None and loops < LOOP_NUDGES:
                    loops += 1
                    await ctx.progress("⚠️ going round in circles (the same few actions again and again): telling the "
                                       "agent to stop and finish, and asking the lead for a note to the owner")
                    _draft_lead_note(ctx, role, workdir, ticket or step_label(ctx.job.payload, ctx.job.kind),
                                     list(recent), loop=exc.message)
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message.startswith(REPEAT_HEAD) and sid is not None and repeat_nudges < REPEAT_NUDGES:
                    repeat_nudges += 1
                    await ctx.progress("⚠️ running the same command again and again: telling the agent to move on")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message == WEB_DIG_NUDGE and sid is not None:  # guidance, not a strike
                    await ctx.progress("⚠️ trying to get around a website: telling the agent to write from its sources")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message == DOC_PROBE_NUDGE and sid is not None:  # guidance, not a strike
                    await ctx.progress("⚠️ trying variations in test files: telling the agent to keep what works")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message == PROBE_NUDGE and sid is not None:  # it is working, just in a loop: not a strike
                    await ctx.progress("⚠️ debugging with probe files: telling the agent to time-box and fall back")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message.startswith(LAW_INTERNALS_NUDGE) and sid is not None:  # guidance, not a strike
                    await ctx.progress("⚠️ reading LAW's own source or state: pointing the agent to LAW's interfaces")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                if exc.message.startswith(OWNER_NOTE_HEAD) and sid is not None:  # the owner's word, not a strike
                    await ctx.progress("📨 passing the owner's note to the agent")
                    cmd = [*base, "--session", sid, exc.message]
                    continue
                strikes = 1 if made_progress(exc.output, work) else strikes + 1
                if sid is None or strikes > STALL_NUDGES:
                    raise Fatal(f"{role} agent kept researching without writing code") from exc
                why = {LOOKUP_NUDGE: "looked up enough APIs: telling the agent to write the code",
                       RUN_CHECKS_NUDGE: "many edits without a build or test run: telling the agent to run them",
                       READ_NUDGE: "read enough: telling the agent to write the change"}.get(
                    exc.message, "reading library internals: redirecting the agent to compile and test instead")
                if exc.message.startswith("You have opened"):
                    why = "reading the same file again: telling the agent to write the change"
                await ctx.progress(f"⚠️ {why}")
                cmd = [*base, "--session", sid, exc.message]
                continue
            except Stalled as exc:
                sid = session_id(exc.output) or (seen_sid[-1] if seen_sid else None)
                if not writes:  # a read-only role: no file to save, only its work to carry on
                    strikes += 1
                    if sid is None or strikes > STALL_NUDGES:
                        raise Fatal(f"{role} agent stalled: {exc}") from exc
                    await ctx.progress(f"⚠️ {role} got no result for {REVIEW_STALL_MINUTES} min: resuming its session")
                    cmd = [*base, "--session", sid, REVIEW_STALL_NUDGE.format(minutes=REVIEW_STALL_MINUTES)]
                    continue
                strikes = 1 if made_progress(exc.output, work) else strikes + 1
                if sid is None or strikes > STALL_NUDGES:
                    raise Fatal(f"{role} agent stalled: {exc}") from exc
                nudge = NUDGE_DOCS if role in DOC_ROLES else NUDGE
                what = "save the next section" if role in DOC_ROLES else "build and fix"
                if finished is not None and role not in DOC_ROLES and strikes >= 2:
                    nudge, what = SPLIT_NUDGE, "split the ticket into smaller steps"
                message = nudge.format(minutes=f"{stall_min:.0f}")
                left = uncommitted(workdir) if finished is not None and role not in DOC_ROLES else []
                if left and (await _gate_problem(ctx, workdir, after_ticket=False)).startswith(UNCOMMITTED_HEAD):
                    message, what = COMMIT_NUDGE.format(files=", ".join(left[:10])), "tick and commit"
                await ctx.progress(f"⚠️ nothing saved for {stall_min:.0f} min: nudging the agent to {what}")
                if role in ("coder", "writer") and strikes >= 2:
                    _draft_lead_note(ctx, role, workdir, ticket or step_label(ctx.job.payload, ctx.job.kind),
                                     list(recent))
                cmd = [*base, "--session", sid, message]

    def _draft_lead_note(ctx: Context, role: str, workdir: Path, ticket: str, activity: list[str], *,
                         loop: str = "", trend: str = "") -> None:
        """Ask the lead (the role's model) for a note in the background; a note becomes a draft the owner approves
        on Telegram before the agent sees it (ADR-0026). One undecided draft per ticket at a time. With `loop` (LAW
        saw the agent going round in circles) the owner hears of it even when the lead has no better note: the draft
        then carries LAW's own diagnosis and LOOP_NOTE. With `trend` (review rounds that do not converge) likewise,
        with that diagnosis and ROUNDS_NOTE; one such draft per project at a time, since each round is a new job."""
        leads = lead.Leads(rt.paths)
        project = str(ctx.job.payload.get("project") or workdir.name)
        if leads.pending_for(ctx.job.id, ticket) is not None or (trend and leads.pending_in(project, ticket)):
            return
        seen = (f"\n\nLAW saw this and has just told the agent:\n{loop}" if loop else
                f"\n\nLAW saw this across the review rounds: {trend}" if trend else "")
        forced = bool(loop or trend)

        async def draft() -> None:
            try:
                answer = await rt.llm.chat(rt.model_id(role), [
                    {"role": "system", "content": lead.PROMPT},
                    {"role": "user", "content": lead.context_message(ticket, activity, workdir) + seen}],
                    temperature=1.0, max_tokens=16000)
            except Exception as exc:  # the lead is an extra: its failure never stops the agent
                await ctx.progress(f"🧭 lead note not drafted: {type(exc).__name__}")
                answer = ""
                if not forced:
                    return
            stuck, diagnosis, note = lead.parse(answer)
            if trend and not (stuck and note):
                stuck, note, diagnosis = True, lead.ROUNDS_NOTE, trend
            elif loop and not (stuck and note):
                stuck, note = True, LOOP_NOTE
                diagnosis = "going round in circles: " + loop.split(":\n", 1)[0].removeprefix(LOOP_HEAD + ": ")
            if not stuck:
                await ctx.progress("🧭 the lead looked: not stuck, no note")
                return
            leads.add(project=project, folder=workdir, ticket=ticket, job=ctx.job.id, diagnosis=diagnosis, note=note)
            await ctx.progress("🧭 the lead drafted a note: waiting for the owner's approval on Telegram")

        task = asyncio.create_task(draft())
        _lead_tasks.add(task)  # keep a reference so the task isn't garbage-collected
        task.add_done_callback(_lead_tasks.discard)

    def _scoped(p: dict[str, Any], memory: ProjectMemory | None = None, writes: bool = True) -> str:
        """The agent's prompt: the brief (or the raw request), the folder to work in, and how to keep `.law/`."""
        carry = p.get("_carry") or {}
        parts = []
        if _dir(p):  # a named or chosen folder: build there, not in a new one
            parts.append(f"Work in this directory and create the project files directly in it: {_workdir(p)}\n"
                         f"Do not create a different project folder.")
        if memory is not None and p.get("section"):
            # one section of a document LAW assembles: LAW tracks the sections and records progress
            parts.append(f"LAW tracks this document's sections and records progress. Do not edit {FOLDER}/PLAN.md "
                         f"or {FOLDER}/PROGRESS.md; just write the section.")
        elif memory is not None:
            parts.append(memory.instructions(ticket=bool(p.get("milestone"))))  # a build stage runs ticket sessions
            if p.get("project"):  # project sessions learn from earlier projects and teach later ones
                parts.append(LESSON_RULE)
                if learned := Lessons(rt.paths).prompt(str(p["role"])):
                    parts.append(learned)
        elif writes:
            parts.append(NEW_PROJECT_MEMORY)
        parts.append(str(carry.get("brief") or p["prompt"]))
        spec = specs.resolve(p)  # fixed instructions from the pipeline (e.g. /proposal's structure), current version
        if spec:
            parts.append(spec)
        return "\n\n".join(parts)

    def _memory(ctx: Context, p: dict[str, Any]) -> ProjectMemory | None:
        """Project memory lives in the folder the user named; a new project creates its own `.law/`."""
        if not _dir(p):
            return None
        memory = ProjectMemory(_workdir(p))
        memory.prepare(ctx.job.parent or ctx.job.id, str(p["prompt"]), (p.get("_carry") or {}).get("brief"))
        return memory

    def _dir(p: dict[str, Any]) -> str | None:
        """The folder the user named, or the one the translator chose for a new project."""
        return p.get("dir") or (p.get("_carry") or {}).get("dir")

    def _workdir(p: dict[str, Any]) -> Path:
        named = _dir(p)
        workdir = Path(named or rt.paths.projects).expanduser()
        if named and not workdir.exists() and workdir.parent.resolve() == rt.paths.projects.resolve():
            workdir.mkdir()  # `/code ~/SourceCode/new-app ...` starts a new project in that folder
        if not workdir.is_dir():
            raise Fatal(f"directory does not exist: {workdir}")
        return workdir

    async def task(ctx: Context) -> Outcome:
        """Run a role as an OpenCode agent. Code-writing roles get an independent review and a fix pass."""
        p = ctx.job.payload
        role = p.get("role", "coder")
        workdir = _workdir(p)
        translate = p.get("translate", role in REVIEWED_ROLES)
        review = p.get("review", role in REVIEWED_ROLES)
        if (translate or review) and ctx.job.parent is None:
            base = {"prompt": p["prompt"], "role": role, **({"dir": str(workdir)} if p.get("dir") else {})}
            stages = [{"kind": "task_translate", "payload": base}] if translate else []
            stages.append({"kind": "task_work", "payload": base})
            if review:
                stages += [{"kind": "task_review", "payload": base}, {"kind": "task_fix", "payload": base}]
            return Stages(stages)
        writes = role in REVIEWED_ROLES
        memory = _memory(ctx, p) if writes else None
        text = await _agent(ctx, role, _scoped(p, memory, writes), workdir, writes=writes, memory=memory)
        return Done({"answer": text, "dir": str(workdir)})

    async def task_translate(ctx: Context) -> Outcome:
        """The translator turns the request into a precise brief, aware of what the project folder already holds."""
        p = ctx.job.payload
        workdir = _workdir(p)
        named = bool(p.get("dir"))
        choose = not named and p["role"] == "coder"
        root = rt.paths.projects
        projects = sorted(d.name for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")) \
            if root.is_dir() else []
        prompt = TRANSLATE.format(
            role=p["role"], request=p["prompt"],
            folder=workdir if named else "a new folder (see below)",
            listing=project_listing(workdir) if named else "(new project)",
            memory=(ProjectMemory(workdir).context() if named else "") or "(none)",
            fixed=FIXED.format(spec=specs.resolve(p)) if specs.resolve(p) else "",
            choose=CHOOSE_FOLDER.format(root=root, projects=", ".join(projects) or "(none)") if choose else "")
        await ctx.progress("📝 translating the request into a brief")
        brief = (await answer(rt, "translator", [{"role": "user", "content": prompt}], ctx)).strip()
        if not brief:
            raise Fatal("the translator returned an empty brief")
        result: dict[str, Any] = {"brief": brief}
        if choose:
            folder = project_folder(brief, root)
            if folder is None:
                raise Fatal("the translator did not name a valid project folder under " + str(root))
            folder.mkdir(parents=True, exist_ok=True)
            result["dir"] = str(folder)
            await ctx.progress(f"📁 project folder: {folder}")
        await ctx.progress(f"📝 brief ready ({len(brief.split())} words)")
        return Done(result)

    async def task_work(ctx: Context) -> Outcome:
        p = ctx.job.payload
        if p.get("milestone") and plan_complete(_workdir(p), int(p.get("version", 1))):
            return Done({"dir": str(_workdir(p))})  # every milestone of this version is ticked
        section = p.get("section")
        if section and section.get("skip_if_written"):
            from law.handlers.proposal import section_written

            doc = _workdir(p) / section["file"]
            if doc.is_file() and section_written(doc.read_text(), section["heading"]):
                return Done({"dir": str(_workdir(p))})  # this section is already in the document
        memory = _memory(ctx, p)
        if p.get("milestone"):
            return await _build_tickets(ctx, p, memory)
        plan_before = memory.plan_text() if memory is not None else ""
        text = await _agent(ctx, p["role"], _scoped(p, memory), _workdir(p), memory=memory)
        if memory is not None and memory.keep_build_sections(plan_before):
            await ctx.progress("LAW put back the build tickets this session removed from .law/PLAN.md")
        record = _workdir(p) / ".law" / "project.json"
        if record.is_file() and not p.get("project"):  # a project an agent scaffolded by hand still reaches the board
            with contextlib.suppress(OSError, ValueError):
                Projects(rt.paths).adopt(_workdir(p))
        return Done({"answer": text, "dir": str(_workdir(p))})

    async def _gate_problem(ctx: Context, folder: Path, *, after_ticket: bool = True, commit_as: str | None = None,
                            reply: str = "", before: str = "", code_dir: Path | None = None) -> str:
        """What is wrong after a ticket, from LAW's own checks (not the agent's word): `.law/check.sh` fails, is
        missing, or product files were left uncommitted. Empty when the ticket is really done. With `commit_as`
        (the session's ticket line, still open), a passing gate makes LAW commit, tick and record the ticket."""
        script = folder / CHECK_SCRIPT
        if not script.is_file():
            return f"{CHECK_SCRIPT} does not exist. Create it now (see the build rules above)."
        await ctx.progress(f"🔍 LAW runs {CHECK_SCRIPT} (the project's whole gate)")
        env = {**agent_env(rt, "coder"), **project_env(folder)}
        try:
            output = await run_cmd(ctx, ["bash", CHECK_SCRIPT], cwd=folder, env=env, timeout_s=CHECK_TIMEOUT_S,
                                   progress_every=10**9)  # the build log is not progress
        except Fatal as exc:
            await ctx.progress(f"❌ {CHECK_SCRIPT} failed: " + ("the next session fixes it first" if after_ticket
                                                              else "the agent is still working on it"))
            return f"{CHECK_SCRIPT} failed:\n{str(exc)[-CHECK_TAIL:]}"
        except TimeoutError:
            return f"{CHECK_SCRIPT} did not finish within {CHECK_TIMEOUT_S // 60} minutes."
        if broken := broken_gate_steps(output):
            await ctx.progress(f"❌ {CHECK_SCRIPT} has a step that never ran: {broken[0][:120]}")
            return GATE_BROKEN_HEAD + " | ".join(broken) + (
                ". Fix that line of the gate so the check really runs (and fails when it should), run it again "
                "and make it pass.")
        if (folder / book_kit.KIT_MARK).is_file():  # a book: its contents must take the reader to every chapter
            try:
                toc = await asyncio.to_thread(book_pdf.toc_problems, folder)
            except book_pdf.BookPdfError as exc:
                toc = [str(exc)]
            if toc:
                await ctx.progress(f"❌ the contents are not all links: {toc[0][:120]}")
                return TOC_HEAD + " | ".join(toc[:20])
        tid = TICKET_ID.match(commit_as or "")
        if tid and ticket_open(folder, tid.group(0)):
            elsewhere, problem = commit_code_repo(code_dir, str(commit_as)) if code_dir else (False, "")
            if problem:
                return problem
            if elsewhere:
                await ctx.progress(f"📦 LAW committed {tid.group(0)} in the code repo {display(code_dir or folder)}")
            try:
                unfinished = finish_ticket(folder, str(commit_as), reply, before, elsewhere=elsewhere)
            except RuntimeError as exc:
                unfinished = f"LAW could not commit the ticket: {exc}"
            if unfinished:
                await ctx.progress(f"🔸 {unfinished.split('. ')[0]}")
                return unfinished
            await ctx.progress(f"☑️ LAW committed and ticked {tid.group(0)}")
        status = await run_cmd(ctx, ["git", "status", "--porcelain"], cwd=folder, timeout_s=60)
        left = [ln[3:] for ln in status.splitlines() if ln[3:] and not ln[3:].startswith(f"{FOLDER}/")]
        if left:
            return UNCOMMITTED_HEAD + ", ".join(left[:20]) + \
                ". Commit them with the ticket they belong to, or remove them."
        await ctx.progress(f"✅ {CHECK_SCRIPT} passed and the work is committed")
        return ""

    async def _kit_up_to_date(ctx: Context, folder: Path) -> None:
        """A document project's copy of LAW's book kit takes the kit's improvements between stages (book_kit.upgrade
        keeps any file an agent changed)."""
        changed = book_kit.upgrade(rt.paths.repo / "templates" / "rnd", folder)
        if book_kit.adopt_readers(folder) and ".law/STYLE.md" not in changed:  # the plan's readers, not the default
            changed.append(".law/STYLE.md")
        if not changed or not (folder / ".git").exists():
            return
        await ctx.progress(f"📚 LAW book kit updated: {', '.join(changed)}")
        await run_cmd(ctx, ["git", "add", "--", *changed], cwd=folder, timeout_s=60)
        await run_cmd(ctx, ["git", "commit", "-q", "-m", "LAW book kit update: " + ", ".join(changed)], cwd=folder,
                      timeout_s=60)

    async def _build_tickets(ctx: Context, p: dict[str, Any], memory: ProjectMemory | None) -> Outcome:
        """One milestone, one fresh agent session per ticket (ADR-0019). LAW names each session's ticket, then
        checks it itself; what fails goes to the next session to fix first. The stage ends when the milestone's
        tickets are ticked and the gate passes, or after IDLE_SESSIONS sessions without progress."""
        folder, version = _workdir(p), int(p.get("version", 1))
        code_dir = Path(p["code_dir"]) if p.get("code_dir") else None
        await _kit_up_to_date(ctx, folder)
        if (folder / book_kit.KIT_MARK).is_file():
            await _break_down(ctx, p, folder, version)
        start = next_ticket(folder, version)
        problem, idle, text = "", 0, ""
        began = time.monotonic()
        for _ in range(TICKETS_PER_STAGE):
            used = time.monotonic() - began
            left = JOB_TIMEOUT_S - used - CHECK_TIMEOUT_S - STAGE_MARGIN_S
            if used >= STAGE_BUDGET_S or left < MIN_SESSION_S:
                await ctx.progress("⏱ this stage's time is used: the next stage continues the milestone")
                break
            parents = tick_split_parents(folder)
            for tid in parents:
                await ctx.progress(f"☑️ {tid}: all its sub-tickets are ticked, so LAW ticked it too")
            if parents and not problem:  # a chapter's tagged ticket may be a split parent
                await _send_chapters(ctx, p, folder, version)
            ticket = next_ticket(folder, version)
            if ticket is None and build_section(folder, version) is not None and not problem:
                break
            if start is not None and ticket is not None and ticket[0] != start[0] and not problem:
                break  # this milestone is done; the next stage takes the next one
            task = TICKET_SESSION.format(ticket=ticket[1], milestone=ticket[0] or "-") if ticket else \
                ALL_TICKED if build_section(folder, version) is not None else FIRST_TICKET
            if ticket:
                task += "\n\n" + TARGETED.format(map=project_map(folder))
                if cmap := chapter_map(folder):
                    task += "\n\n" + CHAPTER_MAP.format(map=cmap)
                if context := ticket_context(folder, version, ticket[0]):
                    task += "\n\n" + context
            if code_dir:
                task += "\n\n" + CODE_REPO_NOTE.format(code_dir=display(code_dir))
            prompt = f"{_scoped(p, memory)}\n\n{GATE_FAILED.format(problem=problem) if problem else ''}{task}"
            session_ticket: list[tuple[str, str] | None] = [ticket]  # the part it works on after a split

            def ticket_done(session_ticket: list[tuple[str, str] | None] = session_ticket) -> bool:
                current, now = session_ticket[0], next_ticket(folder, version)
                if current is None or now == current:
                    return False
                if now is not None and is_split_of(now[1], current[1]):
                    session_ticket[0] = now  # split: the session goes on with the first part it just planned
                    return False
                # Ticked (by the agent itself): end the session so LAW's gate checks and commits it. Waiting for a
                # clean tree dates from agents committing their own work; since LAW commits (2026-11-24) it let
                # DBTC-12's session tick its line and carry on into DBTC-13 (2026-11-26).
                return True

            before = head(folder)
            try:
                known = frozenset(getattr(rt.roles, "roles", None) or ()) or None  # None: accept the plan's tag
                text = await _agent(ctx, ticket_role(str(p["role"]), ticket[1] if ticket else None, known), prompt,
                                    folder,
                                    memory=memory,
                                    timeout_s=min(left, float(p.get("timeout_s", 4 * 3600))),
                                    finished=ticket_done, ticket=ticket[1] if ticket else None)
            except TimeoutError:
                if memory is not None:
                    memory.end_session(ctx.job.id)
                await ctx.progress("⏱ the session used this stage's time: the next stage continues the ticket")
                break
            if memory is not None:
                memory.end_session(ctx.job.id)  # the next ticket starts a fresh session, not this one
            had_problem = bool(problem)
            # After a split the session worked on its first part: finish that one, never the split parent
            # (seen 2026-11-26: DBTC-22 was split into 22.1 code and 22.2 text; LAW finished "DBTC-22" and ticked 22.1
            # with no code written).
            worked = session_ticket[0]
            problem = await _gate_problem(ctx, folder, commit_as=worked[1] if worked else None, code_dir=code_dir,
                                          reply=text, before=before)
            if not problem:
                await _send_chapters(ctx, p, folder, version)
            if not problem:  # proven in this project: other projects of this role get it from now on
                for title in Lessons(rt.paths).harvest(folder, str(p["role"])):
                    await ctx.progress(f"📘 lesson kept for later projects: {title}")
            moved = next_ticket(folder, version) != ticket
            idle = 0 if moved or (had_problem and not problem) else idle + 1
            if start is None:
                start = next_ticket(folder, version)
            if idle >= IDLE_SESSIONS:
                return Done({"answer": text, "dir": str(folder)})
        # Open tickets left: ask the worker for one more build stage if the pipeline has none left (ADR-0021).
        return Done({"answer": text, "dir": str(folder), "_again": next_ticket(folder, version) is not None})

    async def _break_down(ctx: Context, p: dict[str, Any], folder: Path, version: int) -> None:
        """A book's next milestone: each open ticket broken into section tickets before its first session (see
        law.breakdown). A failed or empty answer keeps the ticket as it is."""
        from law.handlers.project import kit_conventions, named_files  # project imports this module

        current = next_ticket(folder, version)
        if current is None:
            return
        plan_file = folder / FOLDER / "PLAN.md"
        section = build_section(folder, version) or ""
        milestone = current[0] or breakdown.milestone_of(section, (TICKET_ID.match(current[1]) or [""])[0])
        todo = breakdown.due(section, milestone, breakdown.asked(folder))
        if not todo:
            return
        request = str(p.get("prompt") or "")
        request += named_files(request)
        await ctx.progress(f"🧩 breaking {len(todo)} ticket(s) of {milestone or 'this milestone'} into section "
                           "tickets")
        for tid, line in todo:
            prompt = breakdown.PROMPT.format(milestone=milestone, ticket=line, tid=tid,
                                             others=breakdown.siblings(section, milestone, tid),
                                             conventions=kit_conventions(folder), request=request)
            try:
                reply = await answer(rt, "translator", [{"role": "user", "content": prompt}], ctx)
            except (Fatal, httpx.HTTPError, TimeoutError) as exc:
                await ctx.progress(f"🔸 {tid} kept whole: the breakdown failed ({str(exc)[:120]})")
                continue
            lines = breakdown.parts(reply, tid)
            if lines and breakdown.insert(plan_file, tid, lines):
                await ctx.progress(f"🧩 {tid}: {len(lines)} section tickets")
            breakdown.record(folder, tid)

    async def _send_chapters(ctx: Context, p: dict[str, Any], folder: Path, version: int) -> None:
        """A book's finished chapters go to the owner as they are done (owner 2026-12-12: "1 chapter done, send a
        copy to me"): the plan's `[sends chapters/<file>.md]` ticket is ticked and the gate passed, so book.pdf is
        current; LAW cuts the chapter out of it and Tony sends it. A failed send is retried after the next ticket."""
        name = str((p.get("spec_args") or {}).get("name") or folder.name)
        plan = build_section(folder, version) or ""
        for file in book_pdf.due_chapters(folder, plan):
            try:
                chapter, pdf = await asyncio.to_thread(book_pdf.chapter_pdf, folder, file,
                                                       folder / "build" / "chapters")
                pages = chapter.last - chapter.first + 1
                caption = CHAPTER_SENT.format(name=name, title=chapter.title, pages=pages)
                await asyncio.to_thread(deliver.to_telegram, rt.paths.env_file, [pdf], caption)
            except (book_pdf.BookPdfError, deliver.DeliveryError, OSError, httpx.HTTPError) as exc:
                await ctx.progress(f"🔸 could not send {file} yet ({str(exc)[:160]}); LAW tries again after the "
                                   "next ticket")
                continue
            book_pdf.mark_sent(folder, file, plan)
            await ctx.progress(f"📤 sent {chapter.title} ({pages} pages) to the owner")

    async def _qa_gate(ctx: Context, folder: Path) -> str:
        """Run the project's gate once for the QA round into a log; the note that tells QA where it is."""
        pack = folder / QA_PACK
        has_gate = (folder / CHECK_SCRIPT).is_file()
        runs = [[CHECK_SCRIPT]] if has_gate else []
        if pack.is_file():  # a pack that runs the gate itself replaces it; else both run
            runs = [[QA_PACK]] if CHECK_SCRIPT in pack.read_text(errors="replace") else [*runs, [QA_PACK]]
        if not runs:
            return ""
        what = " and ".join(f"{r[0]}" for r in runs)
        await ctx.progress(f"🔍 LAW runs {what} once for QA")
        log = rt.paths.tmp / f"qa-gate-{folder.name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = {**agent_env(rt, "qa"), **project_env(folder)}
        outputs, rc = [], 0
        for r in runs:
            try:
                outputs.append(await run_cmd(ctx, ["bash", *r], cwd=folder, env=env, timeout_s=CHECK_TIMEOUT_S * 2,
                                             progress_every=10**9))
            except Fatal as exc:
                outputs.append(str(exc))
                rc = 1
            except TimeoutError:
                outputs.append(f"{r[0]} did not finish within {CHECK_TIMEOUT_S * 2 // 60} minutes")
                rc = 1
        output = "\n".join(outputs)
        log.write_text(output)
        return QA_GATE.format(what=what, result=gate_summary(output, rc), log=display(log))

    async def _qa_round(ctx: Context, p: dict[str, Any]) -> dict[str, Any]:
        """Black-box QA of a project: a fresh session of the QA role (another model than the coder) tests the
        running product against the requirements and keeps .law/BUGS.md; the unresolved bugs go to the fix stage."""
        folder = _workdir(p)
        a = p.get("spec_args") or {}
        spec_file = a.get("spec_file") or f"{a.get('out', 'docs/proposal')}/proposal.md"
        before = {b.id for b in bugs.load(folder)}
        if a.get("kind") == "document":
            return await _editor_round(ctx, p, folder, a, spec_file, before)
        await ctx.progress("🧪 QA: testing the product as a user (black box)")
        task = QA_TASK.format(name=a.get("name", folder.name), version=p.get("version", 1), folder=folder,
                              spec_file=spec_file, now=time.strftime("%Y-%m-%d %H:%M"))
        # The spec too big for QA's memory is searched, as a document's reviewer does (seen 2026-12-05: HabitSpend's
        # 24,755-word proposal.md read whole on the 28K-token QA model; it compacted and re-read it every 4-5 min).
        try:
            context = rt.reg.model(rt.model_id("qa")).context or 32768
        except (AttributeError, KeyError):
            context = 32768
        deny: tuple[str, ...] = ()
        big_note = ""
        big = big_docs(folder, str(Path(spec_file).parent), context)
        if big:
            deny, big_note = big_doc_read(folder, big)
            task += big_note
        reqs = requirements(folder, spec_file)
        if reqs:
            listing = "\n".join(f"- {rid}: {title}" for rid, title in reqs)
            (folder / QA_REQUIREMENTS_FILE).parent.mkdir(parents=True, exist_ok=True)
            (folder / QA_REQUIREMENTS_FILE).write_text(f"# Requirements to test ({spec_file})\n\n{listing}\n")
            task += QA_REQUIREMENTS.format(lines=listing)
        task += await _qa_gate(ctx, folder) + QA_RESULTS_NOTE.format(folder=folder)
        (folder / QA_RESULTS).parent.mkdir(parents=True, exist_ok=True)
        (folder / QA_RESULTS).write_text(f"# QA results, round of {time.strftime('%Y-%m-%d %H:%M')}\n\n")
        ran: list[str] = []
        reply = await _reviewer(ctx, "qa", task, folder, deny_read=deny, sessions=ran)
        report = qa_report(reply, folder)
        for n in range(1, QA_CONTINUES + 1):  # a session that stopped on its plan goes on, with what it knows
            if report.get("tested") or not ran:
                break
            await ctx.progress(f"🧪 QA stopped before its report: continuing the same session ({n}/{QA_CONTINUES})")
            reply = await _reviewer(ctx, "qa", QA_CONTINUE, folder, deny_read=deny, session=ran[-1], sessions=ran)
            report = qa_report(reply, folder)
        if not report.get("tested"):  # seen 2026-10-29: a session stopped mid-sentence and counted as "no bugs", 5/5
            await ctx.progress("🧪 QA ended without a report: testing again")
            reply = await _reviewer(ctx, "qa", task + QA_NO_REPORT, folder, deny_read=deny)
            report = qa_report(reply, folder)
        if report.get("tested") and not json_report(reply).get("tested"):
            await ctx.progress(f"🧪 QA's results come from {QA_RESULTS}: {len(report['tested'])} requirements")
        for n in range(1, QA_VERDICTS + 1):  # every fixed ticket needs QA's verdict: verified or reopened
            waiting = [b.id for b in bugs.load(folder) if b.status == "fixed"]
            if not waiting or not ran:
                break
            await ctx.progress(f"🧪 {len(waiting)} fixed ticket(s) still need QA's retest: asking QA "
                               f"({n}/{QA_VERDICTS})")
            reply = await _reviewer(ctx, "qa", QA_VERDICT_DUE.format(ids=", ".join(waiting)), folder, deny_read=deny,
                                    session=ran[-1], sessions=ran)
            report = qa_report(reply, folder) if not report.get("tested") else report
        missing = [] if report.get("tested") else ["no test results"]
        if report.get("tested") and (left := untested(reqs, [str(t) for t in report["tested"]])):
            missing.append(f"no result for {', '.join(left)} (every requirement needs one, with its id and title "
                           f"as in {QA_REQUIREMENTS_FILE})")
        if not qa_pack_kept(folder):
            missing.append("no regression checks in qa/")
        docs = design_docs(folder, spec_file)
        if docs:  # QA's model cannot see images, so the designer (a vision model) checks the look
            await ctx.progress("🎨 design review: the screens against the design")
            shown = await _reviewer(ctx, "designer", DESIGN_TASK.format(
                name=a.get("name", folder.name), version=p.get("version", 1), folder=folder,
                design=", ".join(docs), now=time.strftime("%Y-%m-%d %H:%M")) + big_note, folder, deny_read=deny)
            if not json_report(shown).get("screens"):
                missing.append("no design review of the screens")
        open_bugs = bugs.unresolved(folder)
        blocking = [b for b in open_bugs if b.severity in bugs.BLOCKING]
        summary = str(report.get("summary") or reply.strip()[-300:])
        await ctx.progress(f"🧪 QA: {len(blocking)} blocking, {len(open_bugs) - len(blocking)} minor. {summary}"[:300])
        new_blockers = [b for b in blocking if b.id not in before and b.severity == "blocker"]
        if new_blockers:
            await _alert_owner(a.get("name", folder.name), str(p.get("project") or folder.name), new_blockers)
        evidence = [NO_EVIDENCE.format(what=", ".join(missing))] if missing else []
        # every open ticket, minor included, keeps the round from passing and goes to the fix stage (owner
        # 2026-12-07: "it can't be marked as done if they still have open tickets")
        return {"open": [*evidence, *bugs.as_issues([*blocking, *(b for b in open_bugs if b not in blocking)])],
                "minor": [],
                "tested": [str(t) for t in report.get("tested", [])][:40], "summary": summary}

    async def _reviewer(ctx: Context, role: str, prompt: str, folder: Path, *, deny_read: tuple[str, ...] = (),
                        session: str | None = None, sessions: list[str] | None = None) -> str:
        """A QA, editor or design session, which only adds findings and sets statuses in .law/BUGS.md: a finding its
        rewrite removed is put back, and `verified` on a finding the fix stage did not mark fixed is undone."""
        before = bugs.path(folder).read_text() if bugs.path(folder).exists() else ""
        ran: list[str] = []
        reply = await _agent(ctx, role, prompt, folder, writes=False, deny_read=deny_read, session=session,
                             sessions=ran)
        if sessions is not None:
            sessions.extend(ran)
        missing = bugs.unestimated(folder, before)
        if missing and (session or ran):
            await ctx.progress(f"⏱ {', '.join(missing)} carry no fix estimate: asking the {role} to add them")
            await _agent(ctx, role, ESTIMATE_DUE.format(ids=", ".join(missing)), folder, writes=False,
                         deny_read=deny_read, session=ran[-1] if ran else session)  # its report stays the answer
        restored = bugs.restore_lost(folder, before)
        if restored:
            await ctx.progress(f"⚠️ the {role} rewrote .law/BUGS.md: LAW put back {', '.join(restored)}")
        bugs.keep_preamble(folder, before)
        kept = bugs.keep_unfixed(folder, before)
        if kept:
            await ctx.progress(f"⚠️ the {role} verified {', '.join(kept)} with no fix made: LAW kept them open for "
                               "the fix stage")
        return reply

    async def _editor_round(ctx: Context, p: dict[str, Any], folder: Path, a: dict[str, Any], spec_file: str,
                            before: set[str]) -> dict[str, Any]:
        """QA for a document: the editor (judge model, another family than the writer) fact-checks and checks the
        build; the designer (a vision model) checks every rendered page for cut or unreadable figures."""
        await _kit_up_to_date(ctx, folder)
        fill = {"name": a.get("name", folder.name), "version": p.get("version", 1), "folder": folder,
                "spec_file": spec_file, "now": time.strftime("%Y-%m-%d %H:%M")}
        sections = doc_sections(folder)
        if sections:
            report = await _editor_by_section(ctx, fill, folder, sections)
            reply = str(report.get("summary", ""))
        else:
            await ctx.progress("🧐 editor: fact-checking every chapter against its sources")
            reply = await _reviewer(ctx, "editor", EDITOR_TASK.format(**fill), folder)
            report = json_report(reply)
            if not report.get("tested"):
                reply = await _reviewer(ctx, "editor", EDITOR_TASK.format(**fill) + QA_NO_REPORT, folder)
                report = json_report(reply)
        # kept with the editor's units until the round ends (seen 2026-11-29: the reviewer after it hit the job's
        # time limit, and the retry redid the page check, an hour)
        done_file = review_progress_file(rt.paths.cache, ctx.job.id, fill["version"])
        done = load_review_progress(done_file)
        if PAGES_UNIT in done:
            shown = str(done[PAGES_UNIT].get("reply", ""))
        else:
            await ctx.progress("🖼 page check: every page for cut or unreadable figures")
            shown = await _reviewer(ctx, "designer", PAGES_TASK.format(**fill), folder)
            if json_report(shown).get("screens"):
                save_review_progress(done_file, {**load_review_progress(done_file), PAGES_UNIT: {"reply": shown}})
        missing = ([] if report.get("tested") else ["no fact-check results"]) + \
            [f"section not fact-checked: {h}" for h in report.get("unchecked", [])] + \
            ([] if json_report(shown).get("screens") else ["no page check"])
        open_bugs = bugs.unresolved(folder)
        blocking = [b for b in open_bugs if b.severity in bugs.BLOCKING]
        summary = str(report.get("summary") or reply.strip()[-300:])
        minor = len(open_bugs) - len(blocking)
        await ctx.progress(f"🧐 editor: {len(blocking)} blocking, {minor} minor. {summary}"[:300])
        new_blockers = [b for b in blocking if b.id not in before and b.severity == "blocker"]
        if new_blockers:
            await _alert_owner(a.get("name", folder.name), str(p.get("project") or folder.name), new_blockers)
        evidence = [NO_EVIDENCE.format(what=", ".join(missing))] if missing else []
        # every open ticket, minor included, keeps the round from passing and goes to the fix stage (owner
        # 2026-12-07: "it can't be marked as done if they still have open tickets")
        return {"open": [*evidence, *bugs.as_issues([*blocking, *(b for b in open_bugs if b not in blocking)])],
                "minor": [],
                "tested": [str(t) for t in report.get("tested", [])][:40], "summary": summary}

    def _watch_rounds(ctx: Context, p: dict[str, Any], qa: dict[str, Any]) -> None:
        """Record the round's open findings; when fix-and-review rounds stop closing them, the owner gets a lead note
        to approve on Telegram (a blocker alert alone only informs: the fix stage takes it next)."""
        folder = _workdir(p)
        counts = lead.record_round(rt.paths, folder, len(qa["open"]))
        if lead.not_converging(counts):
            role = "writer" if (p.get("spec_args") or {}).get("kind") == "document" else "coder"
            _draft_lead_note(ctx, role, folder, lead.REVIEW_ROUNDS_STEP,
                             [str(qa.get("summary", ""))[:300], *[str(i)[:200] for i in qa["open"][:10]]],
                             trend=lead.rounds_diagnosis(counts))

    def _round_over(ctx: Context, p: dict[str, Any]) -> None:
        """The review round ended: the next round checks everything again (sections unchanged since an earlier
        check excepted). Until then a job that runs again (a worker restart, the job time limit) keeps what is done."""
        review_progress_file(rt.paths.cache, ctx.job.id, p.get("version", 1)).unlink(missing_ok=True)

    async def _editor_by_section(ctx: Context, fill: dict[str, Any], folder: Path,
                                 sections: list[dict[str, str]]) -> dict[str, Any]:
        """The editor's fact-check in small units: the whole-document checks, then one session per section. The report
        has a result for every unit; a unit that ended without one (after one retry) is left out, so it counts as
        missing evidence. A unit's result is kept until the round ends, so a job that runs again (a worker restart,
        the job time limit) goes on from the next unit instead of starting the round over."""
        done_file = review_progress_file(rt.paths.cache, ctx.job.id, fill["version"])
        done = load_review_progress(done_file)
        # sections an earlier round fact-checked, by text and footnotes: a later round checks only what the fix stage
        # changed (owner 2026-11-25: round 2 re-checked every section, 1.5 hours, for a handful of edits)
        earlier_file = checked_file(rt.paths.cache, folder)
        earlier = load_review_progress(earlier_file)

        async def unit(key: str, template: str, **extra: Any) -> dict[str, Any]:
            if key in done:
                return done[key]
            prompt = template.format(**{**fill, "now": time.strftime("%Y-%m-%d %H:%M")}, **extra)
            ran: list[str] = []
            report = json_report(await _reviewer(ctx, "editor", prompt, folder, deny_read=EDITOR_DENY_READ,
                                                 sessions=ran))
            if not report.get("tested") and ran:  # the same session writes up what it found (REPORT_DUE)
                await ctx.progress("🧐 the editor stopped before its report: asking the same session to finish it")
                report = json_report(await _reviewer(ctx, "editor", REPORT_DUE, folder, deny_read=EDITOR_DENY_READ,
                                                     session=ran[-1]))
            if not report.get("tested"):  # no session to continue, or it still did not: a fresh one, as before
                report = json_report(await _reviewer(ctx, "editor", prompt + QA_NO_REPORT, folder,
                                                     deny_read=EDITOR_DENY_READ))
            done[key] = report
            save_review_progress(done_file, done)
            return report

        if not done and bugs.ensure_format(folder):
            await ctx.progress("📋 .law/BUGS.md had no finding in LAW's format: reset to LAW's header")

        left = len(sections) + 1 - len(done.keys() - {PAGES_UNIT})
        await ctx.progress(f"🧐 editor: retests, build and coverage, then {len(sections)} sections one at a time"
                           + (f" (going on: {left} of {len(sections) + 1} units left)" if done else ""))
        whole = await unit("whole", EDITOR_WHOLE, headings=doc_headings(folder))
        tested = [str(t) for t in whole.get("tested", [])]
        summaries = [str(whole["summary"])] if whole.get("summary") else []
        unchecked = [] if tested else ["retests, build and coverage"]
        unchanged = []
        for n, sec in enumerate(sections, start=1):
            key, same = section_key(sec), checked_key(sec)
            if key not in done and earlier.get(same, {}).get("tested"):
                got = earlier[same]
                unchanged.append(sec["heading"])
            else:
                if key not in done:
                    await ctx.progress(f"🧐 editor: section {n}/{len(sections)} \"{sec['heading']}\"")
                got = await unit(key, EDITOR_SECTION, n=n, total=len(sections), **sec)
                if got.get("tested"):
                    earlier[same] = got
                    save_review_progress(earlier_file, earlier)
            if got.get("tested"):
                tested += [str(t) for t in got["tested"]]
                if got.get("summary"):
                    summaries.append(str(got["summary"]))
            else:
                unchecked.append(sec["heading"])
        if unchanged:
            await ctx.progress(f"🧐 editor: {len(unchanged)} sections unchanged since an earlier round's check: "
                               + ", ".join(unchanged)[:200])
        summary = " ".join(summaries)[:600]
        if unchecked:
            summary = f"Not checked: {', '.join(unchecked)}. {summary}"
            return {"tested": tested, "summary": summary, "unchecked": unchecked}
        return {"tested": tested, "summary": summary}

    async def _alert_owner(name: str, slug: str, found: list[bugs.Bug]) -> None:
        """A new blocker reaches the owner at once, with its steps and screenshot, not only at the next gate."""
        for bug in found:
            text = (f"🚨 QA found a blocker in {name}: {bug.id} {bug.title}\n\n{bug.body}"[:900]
                    + f"\n\nThe fix stage takes it next. To steer it: /note {slug} <your note>")
            with contextlib.suppress(deliver.DeliveryError):  # not set up: it is still on the board and at the gate
                await asyncio.to_thread(deliver.to_telegram, rt.paths.env_file, bug.screenshots[:1], text)

    async def task_review(ctx: Context) -> Outcome:
        p = ctx.job.payload
        carry = ctx.job.payload["_carry"]
        if carry.get("passed"):  # an earlier review round already passed
            return Done({})
        qa = await _qa_round(ctx, p) if p.get("project") and p.get("rubric_ref") == "project.review" else None
        if qa is not None:
            _watch_rounds(ctx, p, qa)
        if qa is not None and p.get("qa_only"):  # /qa: the product only, no code review
            only: dict[str, Any] = {"score": PASS_SCORE - 1 if qa["open"] else 5,
                                    "issues": [*qa["open"], *qa["minor"]][:16], "summary": f"QA: {qa['summary']}",
                                    "qa": qa}
            _round_over(ctx, p)
            return Done({"review": only})
        report = carry.get("answer", "")
        brief = f"\n\nThe author worked from this brief:\n{carry['brief'][:6000]}" if carry.get("brief") else ""
        rubric = specs.resolve(p, "rubric") or CODE_RUBRIC
        prompt = (f"{rubric}\n\nThe REQUEST was:\n{p['prompt']}{brief}\n\nThe author reported:\n{report[:4000]}\n\n"
                  "Inspect the files the author created or changed (the project may be in a new folder under "
                  "~/SourceCode named after it). Verify claims against the code; do not trust the report.")
        deny = EDITOR_DENY_READ if (_workdir(p) / "chapters").is_dir() else ()
        if deny:
            prompt += DOC_REVIEW_READ
        out = str((p.get("spec_args") or {}).get("out") or "")
        if out:
            try:
                context = rt.reg.model(rt.model_id("reviewer")).context or 32768
            except (AttributeError, KeyError):
                context = 32768
            big = big_docs(_workdir(p), out, context)
            if big:
                patterns, note = big_doc_read(_workdir(p), big)
                deny, prompt = (*deny, *patterns), prompt + note
        reply = await _agent(ctx, "reviewer", prompt, _workdir(p), writes=False, deny_read=deny)
        verdict = parse_verdict(reply)
        if verdict.get("unscored") and len(reply.strip()) < EMPTY_REVIEW_CHARS:
            # no findings to restate (seen: a compacted session ended with one line, then a restated 5/5): review again
            await ctx.progress("the review ended without findings: reviewing again")
            reply = await _agent(ctx, "reviewer", prompt + "\n\nRead each file once, note problems as you go, and end "
                                 "with the JSON verdict.", _workdir(p), writes=False, deny_read=deny)
            verdict = parse_verdict(reply)
        if verdict.get("unscored"):  # ask the same model to state its verdict in the required format
            await ctx.progress("the reviewer gave no score: asking it to state its verdict")
            again = await answer(rt, "reviewer", [{"role": "user", "content": (
                f"Here is your review:\n\n{reply[-6000:]}\n\nState its verdict as JSON only: "
                '{"score": <1-5>, "issues": ["<file or section: problem and fix>"], "summary": "<one sentence>"}')}],
                ctx)
            verdict = parse_verdict(again)
        if qa is not None:  # a round passes only when QA has no unresolved bug and the code review passes
            score = int(verdict.get("score") or 0)
            verdict = {**verdict, "score": min(score, PASS_SCORE - 1) if qa["open"] else score,
                       "issues": [*qa["open"], *verdict.get("issues", [])][:16],
                       "summary": f"QA: {qa['summary']} Code review: {verdict.get('summary', '')}".strip(),
                       "qa": qa}
        if carry.get("diagram_errors"):  # checked by drawing them: the reviewer cannot see this
            verdict = {**verdict, "score": min(int(verdict.get("score") or 0), PASS_SCORE - 1),
                       "issues": [*carry["diagram_errors"], *verdict.get("issues", [])][:12]}
        _round_over(ctx, p)
        return Done({"review": verdict})

    async def task_fix(ctx: Context) -> Outcome:
        p = ctx.job.payload
        carry = ctx.job.payload["_carry"]
        verdict = carry.get("review") or {"score": 1, "issues": list(p.get("issues") or []), "summary": ""}
        if carry.get("passed"):
            return Done({})
        if verdict["score"] >= PASS_SCORE:
            return Done({"answer": carry.get("answer", ""), "review": verdict, "fixed": False, "passed": True,
                         "dir": carry.get("dir")})
        folder = _workdir(p)
        listed = list(verdict["issues"])
        if any(i.startswith("BUG-") for i in listed) and bugs.path(folder).exists():
            # a repeated fix stage (the last one ran out of time) gets only the bugs still to fix, from the file
            left = {b.id: b for b in bugs.load(folder) if b.status in {"open", "reopened"}}
            listed = [i for i in listed if not i.startswith("BUG-")] + bugs.as_issues(
                [left[k] for k in left if any(i.startswith(f"{k} ") for i in verdict["issues"])])
            if not listed:  # the stage before fixed them all: QA retests next
                return Done({"answer": "", "review": verdict, "fixed": True, "passed": False, "dir": carry.get("dir")})
        issues = "\n".join(f"- {i}" for i in listed) or "- raise the quality to client-ready"
        prompt = (f"An independent reviewer scored your work {verdict['score']}/5 for this request:\n{p['prompt']}\n\n"
                  f"Fix every issue below, then rerun the project's checks until they pass and report the output:\n"
                  f"{issues}")
        if any("BUG-" in i for i in verdict["issues"]):
            prompt += ("\n\nBUG-n items are in .law/BUGS.md (steps, expected, actual). Reproduce each, fix it, add a "
                       "test that would have caught it, then change its status word in the heading to fixed and add a "
                       "line \"Fix: <commit> <what changed>\". Never set verified or reopened: QA retests. Do not "
                       "edit qa/: those are QA's regression checks. Fix every listed bug, minor ones included, without "
                       "stopping to ask: no one answers during this stage. A finding you are sure is wrong: set it to "
                       "fixed and give the evidence in its Fix line.")
        spec = specs.resolve(p)
        if spec:
            prompt += f"\n\nThe work must still meet these instructions:\n{spec}"
        memory = _memory(ctx, p)
        if memory is not None:
            prompt = f"{memory.instructions()}\n\n{prompt}"
        to_fix = {i.split(" ", 1)[0] for i in listed if i.startswith("BUG-")}
        if len(to_fix) > ONE_AT_A_TIME_FROM:
            prompt += ONE_AT_A_TIME
        deny: tuple[str, ...] = ()
        out = str((p.get("spec_args") or {}).get("out") or "")
        if out:  # the spec too big for the coder's memory is searched (the reviewer and QA do the same)
            try:
                context = rt.reg.model(rt.model_id(str(p["role"]))).context or 32768
            except (AttributeError, KeyError):
                context = 32768
            if big := big_docs(folder, out, context):
                deny, note = big_doc_read(folder, big)
                prompt += note

        def still_open() -> list[str]:
            ids = {b.id for b in bugs.load(folder) if b.status in {"open", "reopened"}} if to_fix else set()
            return sorted(to_fix & ids, key=lambda b: (len(b), b))

        deadline = time.monotonic() + float(p.get("timeout_s", STAGE_BUDGET_S))
        try:
            ran: list[str] = []
            text = await _agent(ctx, p["role"], prompt, _workdir(p), memory=memory, sessions=ran,
                                timeout_s=deadline - time.monotonic(), deny_read=deny)
            unfixed = still_open()
            for _ in range(FIX_CONTINUES):
                if not unfixed or not ran or deadline - time.monotonic() < 60:
                    break
                await ctx.progress(f"↪️ the fix session stopped with {len(unfixed)} of {len(to_fix)} bugs not fixed: "
                                   "telling it to decide and go on")
                text = await _agent(ctx, p["role"], FIX_CONTINUE.format(left=", ".join(unfixed)), _workdir(p),
                                    memory=memory, session=ran[-1], sessions=ran,
                                    timeout_s=deadline - time.monotonic(), deny_read=deny)
                before, unfixed = unfixed, still_open()
                if len(unfixed) >= len(before):  # it fixed nothing more: QA retests what it has
                    break
        except TimeoutError:
            # Seen 2026-11-28: 26 bugs took longer than one session's 4 h; each timeout used up a retry and the
            # stage died with 12 fixed. Progress made: end cleanly and let one more fix stage go on with the rest.
            fixed_now = [b.id for b in bugs.load(folder) if b.id in to_fix and b.status == "fixed"]
            if not fixed_now:
                raise
            if memory is not None:
                memory.end_session(ctx.job.id)
            await ctx.progress(f"⏱ the fix session used its time with {len(fixed_now)} of {len(to_fix)} bugs fixed: "
                               "the next fix stage goes on with the rest")
            return Done({"answer": "", "review": verdict, "fixed": True, "passed": False, "dir": carry.get("dir"),
                         "_again": True})
        return Done({"answer": text, "review": verdict, "fixed": True, "passed": False, "dir": carry.get("dir")})

    return {"search": search, "task": task, "task_translate": task_translate, "task_work": task_work,
            "task_review": task_review, "task_fix": task_fix}
