"""What each job's agents are doing right now: one status per top-level job, shared by the Console's Agents tab and
Tony's `/jobs`. It answers "is it working, thinking, stuck, or dead?" from the queue, the job's progress events, the
project's `.law/` files and the model server's activity.

Health:
- working  : an agent action (read, command, edit, fetch) in the last 5 minutes
- thinking : no action for a while, but the model is generating (long reasoning or a large file)
- stalled  : no file change for 20 minutes while running (the stall guard nudges at 25)
- queued   : waiting for its turn on the model
- stuck    : a multi-step job with no step running and none failed (needs Restart)
- failed / cancelled / done
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import httpx

from law.handlers.base import STALL_GRACE
from law.queue.jobs import ANSWERS_A_PAGE, Job, Status
from law.queue.store import JobStore

ACTIVE_S = 300
STOPPED = {"failed", "cancelled", "done"}
STALL_S = 1200
COMPLETION = re.compile(r"Chat completion: model=(\S+), (\d+) tokens in ([\d.]+)s \(([\d.]+) tok/s\), prompt: (\d+)")
TICK = re.compile(r"^\s*(?:[-*]|\d+\.)\s*\[[xX]\]", re.MULTILINE)  # "- [x]", "* [x]" or "1. [x]"
OPEN = re.compile(r"^\s*(?:[-*]|\d+\.)\s*\[ \]\s*(.+)$", re.MULTILINE)


def model_activity(llm_internal: str, log: Path) -> dict[str, Any]:
    """Is the model generating now, and how big and fast was its last step (from oMLX's status and log)."""
    out: dict[str, Any] = {"active": None, "last": None}
    try:
        status = httpx.get(f"{llm_internal}/api/status", timeout=3).json()
        out["active"] = int(status.get("active_requests", 0)) > 0
        out["loaded"] = status.get("loaded_models", [])
    except (httpx.HTTPError, ValueError):
        pass
    try:
        with log.open("rb") as fh:
            fh.seek(max(0, log.stat().st_size - 200_000))
            tail = fh.read().decode(errors="replace")
    except OSError:
        return out
    matches = COMPLETION.findall(tail)
    if matches:
        model, tokens, secs, tps, prompt = matches[-1]
        out["last"] = {"model": model, "tokens": int(tokens), "seconds": float(secs), "tok_s": float(tps),
                       "context": int(prompt)}
    pressure = re.findall(r"Memory pressure level: \w+ -> (\w+) \(current=([\d.]+)GB", tail)
    if pressure:
        out["memory"] = {"level": pressure[-1][0], "gb": float(pressure[-1][1])}
    return out


def last_line(error: str | None) -> str | None:
    """The informative end of an error (tracebacks put the cause last)."""
    if not error:
        return None
    parts = [p.strip() for p in re.split(r"\n|\^{3,}", error) if p.strip()]
    return (parts[-1] if parts else error)[:240]


def current_item(plan: str) -> str | None:
    """The plan item being worked on: the first open one, or its first open sub-item when it is a parent ticket
    split into parts (the parent stays open until its parts are done)."""
    best: tuple[int, str] | None = None
    top = -1
    for line in plan.splitlines():
        m = OPEN.match(line)
        indent = len(line) - len(line.lstrip())
        if best is None:
            if m:
                best, top = (indent, m.group(1).strip()), indent
            continue
        if line.strip() and indent <= top:
            break
        if m and indent > best[0]:
            best = (indent, m.group(1).strip())
    return best[1] if best else None


def plan_summary(project: Path) -> dict[str, Any] | None:
    """Ticked/total items in .law/PLAN.md, the next open item, and the latest PROGRESS.md entry."""
    law = project / ".law"
    plan = law / "PLAN.md"
    if not plan.is_file():
        return None
    text = plan.read_text(errors="replace")
    done, todo = len(TICK.findall(text)), OPEN.findall(text)
    current = current_item(text)
    progress = (law / "PROGRESS.md").read_text(errors="replace") if (law / "PROGRESS.md").is_file() else ""
    entries = [e.strip() for e in re.split(r"\n(?=#{2,3} |- \*\*|\d{4}-\d\d-\d\d)", progress) if e.strip()]
    latest = entries[-1] if len(entries) > 1 else ""
    return {"done": done, "total": done + len(todo), "next": current,
            "progress": latest[-600:]}


def _dir(job: Job, children: list[Job]) -> Path | None:
    for j in (job, *reversed(children)):
        for source in (j.payload, j.payload.get("_carry") or {}, j.result or {}):
            if source.get("dir"):
                return Path(str(source["dir"])).expanduser()
    return None


def _title(job: Job) -> str:
    p = job.payload
    fields = p.get("fields") or {}
    text = fields.get("name") or p.get("project") or p.get("prompt") or p.get("text") or p.get("query") or job.kind
    return str(text).strip().splitlines()[0][:100]


def health(job: Job, stage: Job | None, last_action: float | None, last_write: float | None,
           model_active: bool | None, now: float) -> str:
    if job.status is Status.DONE:
        return "done"
    if job.status in {Status.FAILED, Status.DEAD}:
        return "failed"
    if job.status is Status.CANCELLED:
        return "cancelled"
    if job.status is Status.HELD:
        return "held"
    target = stage or job
    if target.status is Status.QUEUED:
        return "queued"
    if stage is None and job.payload.get("_stages"):
        return "stuck"
    if target.status is not Status.RUNNING:
        return "stuck"
    started = target.started or now
    if last_action and now - last_action < ACTIVE_S:
        return "working"
    quiet = now - max(last_write or 0, started)
    # The same rule as the worker's stall guard: a model still generating gets STALL_GRACE times as long.
    if quiet >= STALL_S * (STALL_GRACE if model_active else 1):
        return "stalled"
    return "thinking" if model_active is not False else "stalled"


async def job_status(store: JobStore, job: Job, model: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    now = now or time.time()
    children = await store.children(job.id) if job.payload.get("_stages") else []
    live = [c for c in children if c.status in {Status.QUEUED, Status.RUNNING}]
    stage = live[-1] if live else (children[-1] if children else None)
    watched = stage if stage is not None and live else (None if job.payload.get("_stages") else job)
    events = (await store.events(watched.id))[-200:] if watched else []
    actions = [e for e in events if e.get("event") == "progress"]
    writes = [e for e in actions if str(e.get("data", {}).get("message", "")).startswith("✏️")]
    last_action = actions[-1]["t"] if actions else None
    last_write = writes[-1]["t"] if writes else None
    total = len(job.payload.get("_stages") or [])
    state = health(job, stage if live else None, last_action, last_write, model.get("active"), now)
    project = _dir(job, children)
    recent = [{"t": e["t"], "message": str(e.get("data", {}).get("message", ""))[:160]} for e in actions[-8:]]
    window = [e for e in actions if now - e["t"] < 600]

    def count(prefix: str) -> int:
        return sum(1 for e in window if str(e.get("data", {}).get("message", "")).startswith(prefix))

    return {
        "id": job.id, "kind": job.kind, "title": _title(job), "source": job.source, "status": job.status.value,
        "health": state, "created": job.created, "error": job.error, "error_line": last_line(job.error),
        "stage": None if stage is None else {
            "index": stage.stage + 1, "total": total, "kind": stage.kind, "role": stage.payload.get("role"),
            "status": stage.status.value, "started": stage.started, "id": stage.id},
        "last_action": recent[-1] if recent else None, "last_write": last_write, "recent": recent,
        "last_10min": {"reads": count("📖"), "commands": count("▶"), "edits": count("✏️"), "web": count("🌐")},
        "project": str(project) if project else None,
        "plan": plan_summary(project) if project and project.is_dir() and state not in STOPPED else None,
        "actions": actions_for(state, bool(total), retryable=job.source not in ANSWERS_A_PAGE),
    }


def actions_for(state: str, pipeline: bool, *, retryable: bool = True) -> list[str]:
    """The buttons of a request. "runnow" is added by `statuses` when more than one request is live; a request whose
    answer went to a page (a board turn) is asked again there, so it has no Retry."""
    if state in {"failed", "cancelled"}:
        return ["retry", "skip"] if pipeline else ["retry"] if retryable else []
    if state in {"stalled", "stuck"}:
        return ["restart", "hold", "cancel"] if pipeline else ["hold", "cancel"]
    if state in {"working", "thinking", "queued"}:
        return ["hold", "cancel"]
    if state == "held":
        return ["resume", "cancel"]
    return []


def matches(job: Job, query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    haystack = " ".join([job.id, job.kind, _title(job), str(job.payload.get("project", "")),
                         str((job.payload.get("fields") or {}).get("repo", "")), str(job.payload.get("dir", ""))])
    return q in haystack.lower()


async def statuses(store: JobStore, model: dict[str, Any], query: str = "", recent_s: float = 86400,
                   limit: int = 12) -> list[dict[str, Any]]:
    """Live top-level jobs first, then ones that stopped in the last day (failed ones offer Retry)."""
    now = time.time()
    # Live jobs however old (a book's pipeline runs for days while its searches push it out of the history), then
    # the recent history for the ones that stopped.
    seen: set[str] = set()
    jobs = []
    for j in [*await store.live(), *await store.history(300)]:
        if j.id not in seen and j.parent is None and matches(j, query):
            seen.add(j.id)
            jobs.append(j)
    live = [j for j in jobs if j.status in {Status.QUEUED, Status.RUNNING, Status.WAITING, Status.HELD}]
    def age(j: Job) -> float:
        return now - (j.finished or j.created)

    # failures stay a day (they need a decision); cancels are deliberate, so only an hour
    stopped = [j for j in jobs if (j.status in {Status.FAILED, Status.DEAD} and age(j) < recent_s)
               or (j.status is Status.CANCELLED and age(j) < 3600)]
    finished = [j for j in jobs if j.status is Status.DONE and age(j) < recent_s] if query else []
    picked = [await job_status(store, j, model, now) for j in (live + stopped + finished)[:limit]]
    # a job that stopped is superseded once a newer one works in the same folder (e.g. a project restarted)
    busy = {s["project"] for s in picked if s["health"] not in STOPPED and s["project"]}
    shown = [s for s in picked if s["health"] not in STOPPED or not s["project"] or s["project"] not in busy]
    # More than one request: each one that waits (queued or on hold) can be run now, ahead of the running ones.
    if sum(1 for s in shown if s["health"] not in STOPPED) > 1:
        for s in shown:
            if s["health"] in {"queued", "held"}:
                s["actions"] = ["runnow", *s["actions"]]
    return shown
