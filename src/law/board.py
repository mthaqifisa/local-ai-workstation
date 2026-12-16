"""Project board for the Console's Projects tab: one Jira-style board per project, built from what LAW already
records, so it never drifts from the work.

Tickets come from:
- the pipeline stages of the project's jobs: proposal writing, its review (QA), render and email; the environment
  stage; each QA review round and the fix round after it (the bugs QA reported); the handover document;
- the owner's gates (go / no go on a proposal or plan, verification of a build): "waiting for approval" until the
  owner decides in Telegram;
- the development tickets the coder writes in `.law/PLAN.md` ("- [ ] P-6 ..." under "### M2 ..." milestones),
  with their commits ("P-6: ...") and `.law/PROGRESS.md` entries as logs.

Notes (the owner's, from the Console or Telegram `/note`, and progress notes from the build sessions) live in
`~/LAW/state/boards/<project>.json`. A note names its ticket, or is pinned to the ticket in progress when it was
written.
"""

from __future__ import annotations

import json
import re
import shutil
import statistics
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from law import bugs, estimate, secrets, stage_times
from law.paths import LawPaths
from law.projects import ALLOWED, Project, Projects
from law.queue.jobs import Job, Status, new_id
from law.queue.store import JobStore

# Where a ticket ID ends in text: DBTC-22 must not match DBTC-22.1 (a split part) or DBTC-220 (seen 2026-11-26:
# `\b` matched DBTC-22.1, so LAW ticked the split code ticket done when the split itself was committed).
ID_END = r"(?![\w.]*\d)"

Column = Literal["todo", "progress", "approval", "done", "failed"]
COLUMNS: list[tuple[Column, str]] = [("todo", "To do"), ("progress", "In progress"),
                                     ("approval", "Waiting for approval"), ("done", "Completed"),
                                     ("failed", "Failed / cancelled")]
LIVE = {Status.QUEUED, Status.RUNNING, Status.WAITING, Status.HELD}  # held: paused, not ended
APPROVE = {"awaiting_go": "go", "awaiting_verification": "allgood"}  # the owner's yes at each gate
STOPPED = {Status.FAILED, Status.DEAD, Status.CANCELLED}
DECISIONS = {"go": "Go", "nogo": "No go", "changes": "Needs changes", "allgood": "All good", "resume": "Resumed"}
LOG_LIMIT = 300

# IDs like P-6, DBTC-22.1 and T-ENV-3 (a task section's own prefix)
TICKET = re.compile(r"^(\s*)- \[([ xX])\]\s*([A-Z][A-Z0-9]*(?:-[A-Z][A-Z0-9]*)*-\d+(?:\.\d+)?)\b[:.]?\s*(.*)$")
TASK_SECTION = re.compile(r"^## +(?!Build version\b)(.+?)\s*$", re.MULTILINE)
MILESTONE = re.compile(r"^ {0,3}#{3,}\s+(.+?)\s*$")
STAMP = re.compile(r"(\d{4}-\d\d-\d\d)(?:[ T](\d\d:\d\d))?")


class Note(BaseModel):
    id: str = Field(default_factory=new_id)
    t: float = Field(default_factory=time.time)
    ticket: str | None = None  # None: the ticket in progress at `t`
    author: str = "owner"
    text: str


class NoteIn(BaseModel):
    text: str
    ticket: str | None = None
    author: str = "owner"
    at: float | None = None  # back-dating a note (e.g. a progress email sent earlier)
    to_agent: bool = False  # also deliver it to the agent working on the project (like Telegram /note)


# ---- notes ---------------------------------------------------------------------------------------------------


def deliver_note(folder: Path, ticket: str | None, text: str) -> str:
    """Hand an owner's note to the work: on a finished ticket it becomes a follow-up ticket after the current one
    (the agent is told); otherwise the working agent gets it at its next action. Returns what happened."""
    from law.project_memory import ProjectMemory

    memory = ProjectMemory(folder)
    new = memory.add_followup(ticket, text) if ticket else None
    if new:
        memory.add_note(f"The owner's note on the finished ticket {ticket} is now ticket {new} in .law/PLAN.md, right "
                        f"after your current one: finish your current ticket first, then do {new}.")
        return f"ticket {new} added after the current one"
    memory.add_note(f"(on {ticket}) {text.strip()}" if ticket else text)
    return "the agent gets it at its next action"
def _notes_file(paths: LawPaths, pid: str) -> Path:
    return paths.state / "boards" / f"{pid}.json"


def notes(paths: LawPaths, pid: str) -> list[Note]:
    try:
        data = json.loads(_notes_file(paths, pid).read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return [Note.model_validate(n) for n in data.get("notes", [])] if isinstance(data, dict) else []


def _save_notes(paths: LawPaths, pid: str, items: list[Note]) -> None:
    path = _notes_file(paths, pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"notes": [n.model_dump() for n in items]}, indent=2) + "\n")
    tmp.replace(path)


def add_note(paths: LawPaths, pid: str, text: str, *, ticket: str | None = None, author: str = "owner",
             at: float | None = None) -> Note:
    if not text.strip():
        raise ValueError("the note is empty")
    note = Note(text=text.strip(), ticket=(ticket or "").strip() or None, author=author.strip() or "owner",
                t=at or time.time())
    _save_notes(paths, pid, [*notes(paths, pid), note])
    return note


def delete_note(paths: LawPaths, pid: str, note_id: str) -> None:
    items = notes(paths, pid)
    kept = [n for n in items if n.id != note_id]
    if len(kept) == len(items):
        raise KeyError(note_id)
    _save_notes(paths, pid, kept)


# ---- tickets ---------------------------------------------------------------------------------------------------
class Ticket:
    def __init__(self, tid: str, title: str, kind: str, epic: str, order: float) -> None:
        self.id, self.title, self.kind, self.epic, self.order = tid, title, kind, epic, order
        self.column: Column = "todo"
        self.state = ""  # finer status for the card: queued, running, failed, cancelled, a decision
        self.details = ""
        self.started: float | None = None
        self.finished: float | None = None
        self.jobs: list[str] = []
        self.root = ""  # the pipeline whose attempt counts (a later run supersedes an earlier, stopped one)
        self.steps: list[dict[str, Any]] = []
        self.logs: list[dict[str, Any]] = []
        self.notes: list[dict[str, Any]] = []
        self.est: float | None = None  # the planner's estimate, seconds
        self.eta: dict[str, Any] = {}  # calibrated: expect (s), and for a running ticket due (epoch) and overrun

    def log(self, t: float | None, source: str, text: str) -> None:
        if text.strip():
            self.logs.append({"t": t, "source": source, "text": text.strip()})

    def as_dict(self) -> dict[str, Any]:
        logs = sorted(self.logs, key=lambda e: e["t"] or 0)[-LOG_LIMIT:]
        return {"id": self.id, "title": self.title, "kind": self.kind, "epic": self.epic, "column": self.column,
                "state": self.state, "details": self.details, "started": self.started, "finished": self.finished,
                "jobs": self.jobs, "steps": self.steps, "logs": logs,
                "notes": sorted(self.notes, key=lambda n: n["t"]), "est": self.est, "eta": self.eta}


def _belongs(job: Job, pid: str) -> bool:
    p = job.payload
    return p.get("project") == pid or (p.get("fields") or {}).get("repo") == pid


def _stage_group(spec: dict[str, Any], phase: str, version: int, qa_round: list[int]) -> tuple[str, str, str]:
    """(ticket id, title, kind) for one pipeline stage; stages of one step share a ticket."""
    kind, p = spec["kind"], spec.get("payload", {})
    ref = str(p.get("spec_ref", ""))
    v = f"v{version}"
    if kind == "project_gate":
        gate = p.get("gate", "")
        title = {"proposal": f"Go / no go: proposal {v}", "plan": f"Go / no go: plan {v}"}.get(
            gate, f"Owner verification of build {v}")
        return f"approve-{gate}-{v}", title, "approval"
    if kind == "code_plan":
        return f"plan-{v}", f"Write the plan {v}", "proposal"
    if kind == "project_tickets":
        return f"tickets-{v}", f"Write the tickets {v}", "proposal"
    if phase == "bugfix":  # a /bugfix pipeline (fix, then QA retests) or a QA run (/qa)
        if p.get("qa_run"):
            run = str(p["qa_run"])
            return (f"qarun-{run[7:].replace(' ', '-')}", run, "qa") if kind == "task_review" else ("", "", "")
        which = str(p.get("bugs") or "reported bugs")
        if kind == "task_fix":
            return f"fix-{which}", f"Fix {which}", "bugfix"
        if kind == "task_review":
            return f"retest-{which}", f"QA retest of {which}", "qa"
        return "", "", ""
    if phase == "proposal":
        if kind in {"task_review", "task_fix"}:
            return f"proposal-{v}-qa", f"Review proposal {v} (QA) and apply fixes", "qa"
        if kind in {"proposal_render", "proposal_mail"}:
            return f"proposal-{v}-deliver", f"Render and email proposal {v}", "docs"
        return f"proposal-{v}", f"Research and write proposal {v}", "proposal"
    if ref == "project.env":
        return f"env-{v}", "Prepare the Mac environment (tools and versions)", "setup"
    if ref == "project.handover" or kind in {"proposal_render", "proposal_mail"}:
        return f"handover-{v}", f"Handover document {v} (screenshots, render, email)", "docs"
    if kind == "task_review":
        qa_round[0] += 1
        return f"qa-{v}-{qa_round[0]}", f"QA review round {qa_round[0]}", "qa"
    if kind == "task_fix":
        return f"fix-{v}-{qa_round[0]}", f"Fix the bugs QA reported (round {qa_round[0]})", "bugfix"
    return "", "", ""  # a milestone session: its work shows as the PLAN.md tickets


def _phase(root: Job) -> tuple[str, int]:
    specs = root.payload.get("_stages") or []
    refs = {str(s.get("payload", {}).get("spec_ref", "")) for s in specs}
    version = next((int(s["payload"]["version"]) for s in specs if "version" in s.get("payload", {})), 1)
    if "project.dev" in refs:
        return "develop", version
    if any(s["kind"] == "project_bug_report" for s in specs):
        return "bugfix", version
    if any(s["kind"] == "code_plan" for s in specs) or "proposal.write" in refs:
        return "proposal", version
    return "", version


def _pick(attempts: list[Job]) -> Job:
    """The attempt that counts: the live one, else the latest."""
    live = [j for j in attempts if j.status in LIVE]
    return live[-1] if live else max(attempts, key=lambda j: j.finished or j.started or j.created)


def _column(job: Job | None) -> tuple[Column, str]:
    if job is None:
        return "todo", ""
    if job.status in LIVE:
        return "progress", job.status.value
    if job.status is Status.DONE:
        return "done", ""
    return "failed", "cancelled" if job.status is Status.CANCELLED else "failed"


def _event_text(e: dict[str, Any]) -> str:
    data = e.get("data") or {}
    if e.get("event") == "progress":
        return str(data.get("message", ""))
    if e.get("event") in {"failed", "dead", "cancelled"}:
        return f"{e['event']}: {data.get('error', '')}".strip(": ")
    if e.get("event") in {"started", "requeued", "done"}:
        extra = data.get("reason") or (f"attempt {data['attempt']}" if data.get("attempt") else "")
        return f"{e['event']}{' (' + str(extra) + ')' if extra else ''}"
    return ""


async def _stage_tickets(store: JobStore, project: Project, roots: list[Job], tickets: dict[str, Ticket],
                         dev_jobs: dict[int, list[Job]], dev_order: dict[int, float]) -> None:
    phased = [(root, *_phase(root)) for root in roots]
    phased = [x for x in phased if x[1]]  # e.g. a "resend the email" job is not a phase
    for root_n, (root, phase, version) in enumerate(phased):
        children = await store.children(root.id)
        by_stage: dict[int, list[Job]] = {}
        for c in children:
            by_stage.setdefault(c.stage, []).append(c)
        qa_round = [0]
        # a stage that stopped while a later one ran was skipped by the owner
        reached = max((c.stage for c in children if c.status is Status.DONE or c.status in LIVE), default=-1)
        for i, spec in enumerate(root.payload.get("_stages") or []):
            attempts = by_stage.get(i, [])
            ref = spec.get("payload", {}).get("spec_ref")
            if ref == "project.dev":
                dev_jobs.setdefault(version, []).extend(attempts)
                dev_order.setdefault(version, root_n * 1000 + i)  # the tickets sit where the milestones run
                continue
            tid, title, kind = _stage_group(spec, phase, version, qa_round)
            if not tid:
                continue
            if not attempts and root.status in STOPPED | {Status.DONE}:
                continue  # a stopped pipeline will not reach this stage (unless retried)
            t = tickets.get(tid)
            if t is None:
                epic = f"Proposal v{version}" if phase == "proposal" else f"Build v{version}"
                t = tickets[tid] = Ticket(tid, title, kind, epic, root_n * 1000 + i)
            if t.root != root.id:
                t.root, t.steps, t.finished = root.id, [], None
            job = _pick(attempts) if attempts else None
            column, state = _column(job)
            if column == "failed" and i < reached:
                column, state = "done", "skipped"
            took = (job.finished - job.started if job is not None and job.status is Status.DONE and job.started
                    and job.finished else None)
            t.steps.append({"stage": i + 1, "kind": spec["kind"], "role": spec.get("payload", {}).get("role"),
                            "column": column, "state": state, "job": job.id if job else None,
                            "key": stage_times.key(spec["kind"], ref), "took": took,
                            "since": job.started if job is not None and column == "progress" else None})
            for a in attempts:
                t.jobs.append(a.id)
                if a.started:
                    t.started = min(x for x in (t.started, a.started) if x)
                if a.finished:
                    t.finished = max(t.finished or 0, a.finished)
                events = await store.events(a.id)
                # a job keeps only its latest attempt's start: the first "started" event is when its work began
                # (seen 2026-11-28: the fix round showed 15:09, its third attempt, after 8 hours of fixing)
                first = min((e["t"] for e in events if e.get("event") == "started" and e.get("t")), default=None)
                if first:
                    t.started = min(x for x in (t.started, first) if x)
                for e in events[-LOG_LIMIT:]:
                    t.log(e.get("t"), "agent", _event_text(e))
                review = (a.result or {}).get("review")
                if review:
                    issues = "\n".join(f"- {x}" for x in review.get("issues", [])) or "- no issues"
                    t.log(a.finished, "review", f"Score {review.get('score')}/5: {review.get('summary', '')}\n"
                                                f"{issues}")
                if spec["kind"] == "task_fix":
                    found = ((a.payload.get("_carry") or {}).get("review") or {}).get("issues") or []
                    if found:
                        t.details = "Bugs reported by QA:\n" + "\n".join(f"- {x}" for x in found)
                if spec["kind"] == "project_gate" and a.result and a.result.get("answer"):
                    t.details = str(a.result["answer"])
            _merge_status(t)
            if kind == "approval":
                _approval(t, project, job, root is phased[-1][0])
        if phase == "proposal" and project.feedback and version == project.version:
            t = tickets.get(f"proposal-v{version}")
            if t and not t.details:
                t.details = f"Owner feedback for v{version}:\n{project.feedback}"


def _merge_status(t: Ticket) -> None:
    cols = [s["column"] for s in t.steps]
    if "failed" in cols:
        t.column, t.state = "failed", next(s["state"] for s in t.steps if s["column"] == "failed")
    elif "progress" in cols:
        t.column, t.state = "progress", next(s["state"] for s in t.steps if s["column"] == "progress")
    elif cols and all(c == "done" for c in cols):
        t.column, t.state = "done", ""
    elif "done" in cols:
        t.column, t.state = "progress", "running"  # some steps done, the next not started yet
    else:
        t.column, t.state = "todo", ""
    if t.column in {"todo", "progress"}:
        t.finished = None


def _approval(t: Ticket, project: Project, gate: Job | None, latest: bool) -> None:
    """A gate is waiting for the owner until a decision is recorded after it."""
    if gate is None or gate.status is not Status.DONE:
        return
    t.finished = gate.finished
    asked = gate.finished or 0
    decided = [e for e in project.history if e.event in DECISIONS
               and datetime.fromisoformat(e.at).timestamp() >= asked - 5]
    if decided:
        d = decided[0]
        when = datetime.fromisoformat(d.at).timestamp()
        t.column, t.state, t.finished = "done", DECISIONS[d.event], when
        t.log(when, "decision", f"Owner: {DECISIONS[d.event]}" + (f"\n{d.note}" if d.note else ""))
    elif latest and project.state in {"awaiting_go", "awaiting_verification"}:
        t.column, t.state, t.finished = "approval", "waiting", None
    else:
        t.column, t.state = "done", "superseded"


def _commits(folder: Path) -> list[tuple[float, str, str]]:
    try:
        out = subprocess.run(["git", "-C", str(folder), "log", "--format=%ct%x09%h%x09%s", "-n", "2000"],
                             capture_output=True, text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in out.splitlines():
        ct, _, rest = line.partition("\t")
        sha, _, subject = rest.partition("\t")
        if ct.isdigit():
            rows.append((float(ct), sha, subject))
    return sorted(rows)


def _progress_entries(folder: Path) -> list[tuple[float | None, str]]:
    path = folder / ".law" / "PROGRESS.md"
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    out: list[tuple[float | None, str]] = []
    for chunk in re.split(r"\n(?=## )", text):
        if not chunk.startswith("## "):
            continue
        m = STAMP.search(chunk.splitlines()[0])
        t = datetime.strptime(f"{m.group(1)} {m.group(2) or '00:00'}", "%Y-%m-%d %H:%M").timestamp() if m else None
        out.append((t, chunk.strip()))
    return out


def plan_tickets(text: str) -> list[dict[str, Any]]:
    """Development tickets in a PLAN.md build section: id, title, done, milestone and the indented details."""
    out: list[dict[str, Any]] = []
    milestone = ""
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        head = MILESTONE.match(line)
        if head:
            milestone, current = head.group(1), None
            continue
        m = TICKET.match(line)
        if m:
            current = {"id": m.group(3), "title": m.group(4).strip(), "done": m.group(2) != " ",
                       "milestone": milestone, "indent": len(m.group(1)), "details": []}
            out.append(current)
            continue
        if not line.strip():
            continue
        if current is not None and len(line) - len(line.lstrip()) > current["indent"]:
            current["details"].append(line.strip())
        else:
            current = None  # e.g. a "Milestone gate:" line ends the ticket
    for t in out:
        full, t["est"] = estimate.parse(" ".join([t["title"], *t.pop("details")]).strip())
        t["title"] = re.split(r"\s*\bAcceptance\b", full)[0].strip(" .;:")
        t["details"] = full
        t.pop("indent")
    return out


async def _plan_tickets(store: JobStore, project: Project, tickets: dict[str, Ticket],
                        dev_jobs: dict[int, list[Job]], dev_order: dict[int, float]) -> None:
    from law.handlers.tasks import build_section

    folder = Path(project.dir)
    commits = _commits(folder)
    progress = _progress_entries(folder)
    # the current version's tickets show even before (or long after, once job history is pruned) its sessions run
    after = max((t.order for t in tickets.values()), default=0) + 1
    for version in sorted({*dev_jobs, project.version}):
        jobs = sorted(dev_jobs.get(version, []), key=lambda j: j.started or j.created)
        section = build_section(folder, version)
        if not section:
            continue
        events = []
        for j in jobs:
            events += [e for e in await store.events(j.id) if e.get("event") == "progress"]
        live = [j for j in jobs if j.status in LIVE]
        stopped = bool(jobs) and not live and jobs[-1].status in STOPPED
        clock = min((j.started for j in jobs if j.started), default=None)
        first_open = True
        for n, item in enumerate(plan_tickets(section)):
            tid = item["id"]
            t = tickets[tid] = Ticket(tid, item["title"], "dev", item["milestone"] or f"Build v{version}",
                                      dev_order.get(version, after) + n / 1000)
            t.details, t.est = item["details"], item["est"]
            mine = [c for c in commits if re.match(rf"{re.escape(tid)}{ID_END}", c[2])] or \
                   [c for c in commits if re.search(rf"\b{re.escape(tid)}{ID_END}", c[2])]
            for ct, sha, subject in mine:
                t.log(ct, "commit", f"{sha} {subject}")
            for pt, entry in progress:
                if re.search(rf"\b{re.escape(tid)}{ID_END}", entry):
                    t.log(pt, "progress", entry[:4000])
            t.started = clock
            if item["done"]:
                t.column = "done"
                t.finished = mine[-1][0] if mine else None
            elif first_open and live:
                t.column, t.state = "progress", live[-1].status.value
                t.jobs = [live[-1].id]
            elif first_open and stopped:
                t.column, t.state = "failed", "cancelled" if jobs[-1].status is Status.CANCELLED else "failed"
                t.finished = jobs[-1].finished
                if jobs[-1].error:
                    t.log(jobs[-1].finished, "error", jobs[-1].error[-2000:])
            else:
                t.started = None
            if not item["done"]:
                first_open = False
            end = t.finished if t.column in {"done", "failed"} else (time.time() if t.column == "progress" else None)
            if t.started and end:
                for e in events:
                    if t.started <= e["t"] <= end:
                        t.log(e["t"], "agent", _event_text(e))
            if t.finished:
                clock = t.finished


def task_sections(plan: str) -> list[tuple[str, str]]:
    """The PLAN.md sections other than the build's ("## Task 2026-11-25 Environment check"), with their text."""
    heads = list(TASK_SECTION.finditer(plan))
    out = []
    for m in heads:
        end = plan.find("\n## ", m.end())
        out.append((m.group(1), plan[m.end(): end if end >= 0 else len(plan)]))
    return out


def _task_tickets(project: Project, tickets: dict[str, Ticket]) -> None:
    """Tickets of the plan's other sections (an environment check, a one-off task) show under their section, ticked
    or open (seen 2026-11-27: the tech trial's T-ENV-1..7 were on no board; only the stage card was)."""
    folder = Path(project.dir)
    try:
        plan = (folder / ".law" / "PLAN.md").read_text()
    except OSError:
        return
    commits = _commits(folder)
    base = min((t.order for t in tickets.values() if t.kind == "setup"), default=0.0)
    sections = task_sections(plan)
    for s_n, (title, text) in enumerate(sections):
        # an agent starting over writes a new list: an earlier list's open steps are superseded, not pending (seen
        # 2026-11-28: the fix round's T-BUG-13..18 stayed in To do next to its later T2-1..9 and the BUG cards)
        superseded = s_n < len(sections) - 1
        for n, item in enumerate(plan_tickets(text)):
            tid = item["id"]
            if tid in tickets:
                continue
            t = tickets[tid] = Ticket(tid, item["title"], "setup", title, base + (s_n + 1) / 100 + n / 10_000)
            t.details = item["details"]
            mine = [c for c in commits if re.search(rf"\b{re.escape(tid)}{ID_END}", c[2])]
            for ct, sha, subject in mine:
                t.log(ct, "commit", f"{sha} {subject}")
            if item["done"]:
                t.column, t.finished = "done", mine[-1][0] if mine else None
            elif superseded:
                t.column, t.state = "done", "skipped (a later list replaced it)"


def _attach_notes(paths: LawPaths, project: Project, tickets: dict[str, Ticket]) -> list[dict[str, Any]]:
    """Each note on its ticket; a note without one goes to the ticket in progress when it was written."""
    general = []
    for note in notes(paths, project.id):
        target = tickets.get(note.ticket) if note.ticket else _active_at(tickets, note.t)
        entry = note.model_dump()
        if target is None:
            general.append(entry)
        else:
            entry["pinned"] = note.ticket is None
            target.notes.append(entry)
    return sorted(general, key=lambda n: n["t"])


def _active_at(tickets: dict[str, Ticket], t: float) -> Ticket | None:
    now = time.time()
    def end(k: Ticket) -> float:
        return k.finished or (now if k.column == "progress" else 0)

    hits = [k for k in tickets.values() if k.started and k.started <= t <= end(k) and k.kind != "approval"]
    if not hits:
        hits = [k for k in tickets.values() if k.column == "approval"]
    # the most specific: a development ticket over a whole stage, then the one started last
    return max(hits, key=lambda k: (k.kind == "dev", k.started or 0), default=None)


BUG_COLUMN: dict[str, tuple[Column, str]] = {"open": ("todo", "open"), "reopened": ("todo", "reopened"),
                                             "fixed": ("progress", "fixed, awaiting QA retest"),
                                             "verified": ("done", "verified by QA")}


def _bug_tickets(project: Project, tickets: dict[str, Ticket]) -> None:
    """A ticket per bug in `.law/BUGS.md`: written by the QA agent and the owner (`/bugfix`), never by hand here."""
    for n, bug in enumerate(bugs.load(Path(project.dir))):
        t = tickets[bug.id] = Ticket(bug.id, bug.title, "bug", "Bugs", 10**9 + n)
        column, state = BUG_COLUMN.get(bug.status, ("todo", bug.status))
        t.column, t.state = column, f"{bug.severity} · {state}"
        t.details = f"Reported by {bug.reporter} on {bug.when}.\n\n{bug.body}".strip()


async def build(paths: LawPaths, store: JobStore, pid: str) -> dict[str, Any]:
    project = Projects(paths).get(pid)
    roots = sorted([j for j in await store.history(1000) if j.parent is None and _belongs(j, project.id)],
                   key=lambda j: j.created)
    tickets: dict[str, Ticket] = {}
    dev_jobs: dict[int, list[Job]] = {}
    dev_order: dict[int, float] = {}
    await _stage_tickets(store, project, roots, tickets, dev_jobs, dev_order)
    await _plan_tickets(store, project, tickets, dev_jobs, dev_order)
    _task_tickets(project, tickets)
    _bug_tickets(project, tickets)
    if project.state == "awaiting_go" and not any(t.column == "approval" for t in tickets.values()):
        gate = Ticket(f"approve-plan-v{project.version}", f"Go / no go: plan v{project.version}", "approval",
                      "Planning", -1)  # an adopted plan has no gate job
        gate.column, gate.state = "approval", "waiting"
        tickets[gate.id] = gate
    general = _attach_notes(paths, project, tickets)
    ordered = sorted(tickets.values(), key=lambda k: k.order)
    now = time.time()
    dev = [t for t in ordered if t.kind == "dev"]
    counted, later = _round_items(paths, project, ordered, now)
    steps, step_notes = _proposal_items(paths, ordered, now)
    later.update(step_notes)
    fc = estimate.forecast([*steps, *(estimate.Item(t.id, t.column, t.est, t.started, t.finished) for t in dev),
                            *counted], now)
    for t in ordered:
        if t.id in fc.tickets:
            t.eta = fc.tickets[t.id]
        elif t.id in later:
            t.eta = later[t.id]
    return {
        "project": {"id": project.id, "name": project.name, "state": project.state, "version": project.version,
                    "dir": project.dir, "summary": project.summary, "stack": project.stack,
                    "live": (live := any(r.status in LIVE for r in roots)),
                    "approve": None if live else APPROVE.get(project.state),
                    "history": [e.model_dump() for e in project.history], "eta": fc.project(now)},
        "columns": [{"id": c, "label": label} for c, label in COLUMNS],
        "tickets": [t.as_dict() for t in ordered],
        "notes": general,
    }


UNIT = re.compile(r"\bsection (\d+)/(\d+)\b")  # the editor's progress line as it starts each section


def _round_items(paths: LawPaths, project: Project, ordered: list[Ticket], now: float) -> tuple[
        list[estimate.Item], dict[str, dict[str, Any]]]:
    """Estimates for the QA and fix rounds, which no planner estimates. Returned: the rounds the project's finish
    counts (the running ones, the next fix round and the QA retest after it) as forecast items, and the later,
    if-needed rounds' figures on their own (a round runs only while bugs are left).

    A project's first QA round has no round of its own to go by (owner 2026-12-05: the dashboard showed no finish
    time during HabitSpend's first QA round). It then takes LAW's record of QA rounds in earlier projects (every
    finished round is added to law.stage_times), else this project's typical ticket, said so on the card."""
    rounds = [t for t in ordered if t.kind in {"qa", "bugfix"} and not PROPOSAL_STEP.match(t.id)]
    took: dict[str, list[float]] = {"qa": [], "bugfix": []}
    finished_rounds = []
    for t in rounds:
        if t.column == "done" and t.state != "skipped" and t.started and t.finished and t.finished > t.started:
            took[t.kind].append(t.finished - t.started)
            finished_rounds.append({"job": f"{project.id}:{t.id}:{round(t.started)}", "key": ROUND_KEY[t.kind],
                                    "seconds": round(t.finished - t.started, 1), "at": round(now)})
    record = stage_times.StageTimes(paths)
    record.record(finished_rounds)
    typical = record.typical()
    spans = [t.finished - t.started for t in ordered
             if t.kind == "dev" and t.column == "done" and t.started and t.finished and t.finished > t.started]
    ticket = statistics.median(spans) if spans else None
    found = bugs.load(Path(project.dir))
    to_fix = [b for b in found if b.status in {"open", "reopened"}]
    fixed = sum(b.status == "fixed" for b in found)
    items: list[estimate.Item] = []
    later: dict[str, dict[str, Any]] = {}
    last_qa: float | None = None
    fix_seen = qa_after_fix = False
    for t in rounds:
        if t.column not in {"todo", "progress"}:
            continue
        span, basis = None, ""
        if t.kind == "qa":
            span, basis = _qa_expect(t, took["qa"], last_qa, typical.get(ROUND_KEY["qa"]), ticket)
            last_qa = span or last_qa
        elif not fix_seen:  # the next fix round: the bugs open now are its work
            elapsed = now - t.started if t.column == "progress" and t.started else 0.0
            span = estimate.fix_expect([b.est for b in to_fix], fixed if elapsed else 0, elapsed)
            tagged = sum(1 for b in to_fix if b.est)
            basis = (f"its own rate so far: {fixed} bugs fixed, {len(to_fix)} to go" if elapsed and fixed else
                     f"QA's estimates for {tagged} of the {len(to_fix)} open bugs"
                     + (" (the rest count as the median one)" if tagged < len(to_fix) else "") if tagged else
                     f"{len(to_fix)} open bugs carry no estimate yet")
        elif took["bugfix"]:
            span, basis = statistics.median(took["bugfix"]), "as long as this project's finished fix rounds"
        elif ROUND_KEY["bugfix"] in typical:
            span, runs = typical[ROUND_KEY["bugfix"]]
            basis = f"LAW's record of fix rounds in earlier projects ({runs})"
        contingent = qa_after_fix and t.column == "todo"
        if t.kind == "bugfix":
            fix_seen = True
        elif fix_seen:
            qa_after_fix = True
        if contingent:
            if span is not None:
                later[t.id] = {"expect": span, "basis": basis, "if_needed": True}
            continue
        if span is None and basis:
            later[t.id] = {"basis": basis}  # the card says why; the project's finish counts it as unknown
        items.append(estimate.Item(t.id, t.column, None, t.started, None, span, basis, stage=True))
    for t in ordered:
        if t.kind == "bug":
            bug = next((b for b in found if b.id == t.id), None)
            if bug is not None:
                t.title, t.est = estimate.parse(bug.title)
                if bug.status in {"open", "reopened"} and t.est:
                    later[t.id] = {"expect": t.est, "basis": "QA's estimate of the time to fix it"}
    return items, later


PROPOSAL_STEP = re.compile(r"^(?:proposal-v\d+(?:-qa|-deliver)?|tickets-v\d+|plan-v\d+)$")  # before the owner's Go


def _proposal_items(paths: LawPaths, ordered: list[Ticket], now: float) -> tuple[list[estimate.Item],
                                                                              dict[str, dict[str, Any]]]:
    """Estimates for the steps before the owner's Go (research and writing, review, delivery, the tickets), which
    no planner estimates: each step at this proposal's own pace for the same step (its finished sections), else at
    LAW's record of earlier runs (law.stage_times). Every finished step shown is added to that record."""
    record = stage_times.StageTimes(paths)
    mine = [t for t in ordered if PROPOSAL_STEP.match(t.id)]
    record.record([{"job": s["job"], "key": s["key"], "seconds": round(s["took"], 1), "at": round(now)}
                   for t in mine for s in t.steps if s.get("took")])
    typical = record.typical()
    items: list[estimate.Item] = []
    notes: dict[str, dict[str, Any]] = {}
    for t in mine:
        if t.column not in {"todo", "progress"}:
            continue
        own: dict[str, list[float]] = {}
        for s in t.steps:
            if s.get("took"):
                own.setdefault(s["key"], []).append(s["took"])
        remaining, unknown, uses = 0.0, 0, set()
        for s in t.steps:
            if s["column"] == "done":
                continue
            k = s["key"]
            if own.get(k):
                typ, src = statistics.median(own[k]), "own"
            elif k in typical:
                typ, src = typical[k][0], "record"
            elif s["kind"] in stage_times.QUICK_S:
                typ, src = stage_times.QUICK_S[s["kind"]], "quick"
            else:
                unknown += 1
                continue
            uses.add(src)
            ran = now - s["since"] if s["column"] == "progress" and s.get("since") else 0.0
            remaining += max(typ - ran, 0.1 * typ) if ran else typ
        if unknown:
            notes[t.id] = {"basis": f"no record yet for {unknown} of its steps; LAW times them as they finish"}
            items.append(estimate.Item(t.id, t.column, stage=True))
            continue
        elapsed = now - t.started if t.column == "progress" and t.started else 0.0
        items.append(estimate.Item(t.id, t.column, None, t.started, None, elapsed + remaining,
                                   _step_basis(t, own, typical, uses), stage=True))
    return items, notes


def _step_basis(t: Ticket, own: dict[str, list[float]], typical: dict[str, tuple[float, int]], uses: set[str]) -> str:
    parts = []
    sections = [s for s in t.steps if s["key"] == "task_work:proposal.section"]
    if "own" in uses and sections:
        done = sum(1 for s in sections if s["column"] == "done")
        each = round(statistics.median(own["task_work:proposal.section"]) / 60)
        parts.append(f"its own pace: {done} of {len(sections)} sections written, about {each} min each")
    elif "own" in uses:
        parts.append("its own pace on the steps it finished")
    if "record" in uses:
        runs = max((typical[s["key"]][1] for s in t.steps if s["key"] in typical), default=0)
        parts.append(f"LAW's record of earlier runs ({runs} at most per step)")
    if "quick" in uses:
        parts.append("a few minutes for the steps that run no model")
    return "; ".join(parts)


ROUND_KEY = {"qa": "round:qa", "bugfix": "round:bugfix"}  # QA and fix rounds in LAW's record (law.stage_times)


def _qa_expect(t: Ticket, took: list[float], last: float | None, record: tuple[float, int] | None = None,
               ticket: float | None = None) -> tuple[float | None, str]:
    if t.column == "progress" and t.started:
        units = [(e["t"], m) for e in t.logs if e["t"] and e["t"] >= t.started and (m := UNIT.search(e["text"]))]
        if units:
            at, m = max(units, key=lambda u: u[0])
            span = estimate.review_expect(t.started, at, int(m.group(1)), int(m.group(2)))
            if span:
                return span, f"its own pace: {int(m.group(1))} of {int(m.group(2)) + 1} units done"
    if took:
        return statistics.median(took), "as long as this project's finished QA rounds"
    if last:
        return last, "as long as the QA round before it"
    if record:
        return record[0], f"LAW's record of QA rounds in earlier projects ({record[1]})"
    if ticket:
        return ticket, "no QA round on record yet: counted as this project's typical ticket"
    return None, ""


def summaries(paths: LawPaths) -> list[dict[str, Any]]:
    return [{"id": p.id, "name": p.name, "state": p.state, "version": p.version} for p in Projects(paths).all()]


def _check_folder(paths: LawPaths, folder: Path) -> None:
    real, roots = folder.resolve(), (paths.projects.resolve(), paths.rnd.resolve())
    if (not any(real.is_relative_to(r) and real != r for r in roots)
            or paths.repo.resolve().is_relative_to(real)):
        raise ValueError(f"{folder} is not a project folder under {paths.projects} or {paths.rnd}; delete it by hand")


def _remove_files(paths: LawPaths, project: Project, code: bool) -> str | None:
    folder = Path(project.dir)
    _notes_file(paths, project.id).unlink(missing_ok=True)
    for name in ("session.json", "NOTES.md"):
        (folder / ".law" / name).unlink(missing_ok=True)
    if not code or not folder.is_dir():
        return None
    paths.trash.mkdir(parents=True, exist_ok=True)
    dest = paths.trash / f"project-{project.id}-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.move(str(folder), dest)
    return str(dest)


def _owner_chat(paths: LawPaths, project: Project) -> int | None:
    """The Telegram chat for this project's gates: an adopted project has none yet, so the owner's."""
    allowed = secrets.allowed_telegram_ids(secrets.read(paths.env_file))
    return project.chat or (min(allowed) if allowed else None)


async def approve(paths: LawPaths, store: JobStore, resolve: Callable[[Job], Job], pid: str) -> dict[str, Any]:
    """The Console's Approve button: the same decision job as Telegram's /go or /allgood, reported in the chat.
    Raises ValueError when no approval is waiting or the project already has a job running."""
    project = Projects(paths).get(pid)
    action = APPROVE.get(project.state)
    if action is None:
        raise ValueError(f"{project.name} is not waiting for approval")
    return await decide(paths, store, resolve, pid, action)


async def decide(paths: LawPaths, store: JobStore, resolve: Callable[[Job], Job], pid: str, action: str,
                 note: str = "") -> dict[str, Any]:
    """The owner's decision from the Console (Go, No go, All good, Needs changes): the same project_step job as
    Telegram's buttons, reported in the chat. ValueError when the project is not waiting for this decision or
    already has a job running."""
    project = Projects(paths).get(pid)
    if action not in ALLOWED.get(project.state, set()):
        raise ValueError(f"{project.name} is not waiting for {DECISIONS.get(action, action)}")
    if any(j.status in LIVE for j in await store.history(1000) if j.parent is None and _belongs(j, project.id)):
        raise ValueError(f"{project.name} has a job running")
    chat = _owner_chat(paths, project)
    reply = {"chat_id": chat, "status_id": None, "file_field": None, "then": None} if chat else None
    job = await store.submit(resolve(Job(kind="project_step", source="telegram" if chat else "console", reply_to=reply,
                                         payload={"project": project.id, "action": action, "note": note,
                                                  "chat": chat})))
    return {"job": job.id, "action": action}


async def delete_project(paths: LawPaths, store: JobStore, pid: str, *, code: bool = False) -> dict[str, Any]:
    """Remove a project from LAW: its board notes, its jobs with their logs, its machine-local session and pending
    notes, and its index entry. With `code`, the project folder moves to LAW's trash (kept for the trash retention,
    then deleted). Refused while one of its jobs runs."""
    import asyncio

    registry = Projects(paths)
    project = registry.get(pid)
    everything = await store.history(5000)
    jobs = [j for j in everything if _belongs(j, project.id)]
    if any(j.status in LIVE for j in jobs if j.parent is None):
        raise ValueError(f"{project.name} has a job running; cancel it first")
    if code:
        await asyncio.to_thread(_check_folder, paths, Path(project.dir))
    ids = {j.id for j in jobs} | {j.id for j in everything if j.parent and j.parent in {k.id for k in jobs}}
    for job_id in ids:
        await store.delete(job_id)
    registry.forget(project.id)
    trashed = await asyncio.to_thread(_remove_files, paths, project, code)
    return {"deleted": project.id, "jobs": len(ids), "trashed": trashed}
