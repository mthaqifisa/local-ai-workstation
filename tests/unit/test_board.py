"""Project board (the Console Projects tab): tickets from pipeline stages, gates and PLAN.md; notes; deleting a project."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from typing import Any

import fakeredis
import pytest
from fastapi.testclient import TestClient

from law import board
from law.api import create_app
from law.paths import LawPaths
from law.projects import Project, Projects
from law.queue.jobs import Job, Status
from law.queue.store import JobStore

REPO = Path(__file__).resolve().parents[2]
PLAN = """# Plan

## Build version 1

### M1 Backend
- [x] P-1 Skeleton with health endpoint.
      Acceptance: mvn verify green.
- [ ] P-2 Products API
      (validation, 409 on duplicates). Acceptance: ITs.
Milestone gate: verify green.

### M2 UI
- [ ] P-3 Scan screen
"""


def _paths(sandbox: Path, tmp_path: Path) -> LawPaths:
    repo = tmp_path / "repo"
    shutil.copytree(REPO / "settings", repo / "settings")
    return LawPaths(repo=repo, home=sandbox / "LAW", user_home=sandbox)


def _project(paths: LawPaths, state: str = "developing") -> Project:
    folder = paths.projects / "pantry"
    (folder / ".law").mkdir(parents=True)
    (folder / ".law" / "PLAN.md").write_text(PLAN)
    (folder / ".law" / "PROGRESS.md").write_text("# Progress\n\n## 2026-10-25 10:00 · P-1 done\nhealth green\n")
    project = Project(id="pantry", name="Pantry", dir=str(folder), summary="s", details="d", state=state)  # type: ignore[arg-type]
    project.log("created")
    Projects(paths).save(project)
    return project


def _specs() -> list[dict[str, Any]]:
    base = {"project": "pantry", "version": 1}
    return [{"kind": "task_work", "payload": {**base, "spec_ref": "project.env"}},
            {"kind": "task_work", "payload": {**base, "spec_ref": "project.dev", "milestone": True}},
            {"kind": "task_review", "payload": {**base, "spec_ref": "project.fix"}},
            {"kind": "task_fix", "payload": {**base, "spec_ref": "project.fix"}},
            {"kind": "project_gate", "payload": {"project": "pantry", "gate": "verify"}}]


async def _stage(store: JobStore, root: Job, index: int, status: Status, **extra: Any) -> Job:
    spec = root.payload["_stages"][index]
    job = Job(kind=spec["kind"], payload={**spec["payload"], **extra.pop("payload", {})}, parent=root.id,
              stage=index, status=status, started=time.time() - 600 + index, **extra)
    await store.save(job)
    await store.r.zadd("law:history", {job.id: job.created})
    return job


def test_plan_tickets_read_milestones_ids_and_details():
    items = board.plan_tickets(PLAN.split("## Build version 1", 1)[1])
    assert [(t["id"], t["done"], t["milestone"]) for t in items] == [
        ("P-1", True, "M1 Backend"), ("P-2", False, "M1 Backend"), ("P-3", False, "M2 UI")]
    assert items[1]["title"] == "Products API (validation, 409 on duplicates)"  # title stops at the acceptance
    assert items[1]["details"].endswith("Acceptance: ITs.")
    assert "Milestone gate" not in items[1]["details"]


async def test_board_columns_from_stages_plan_and_notes(sandbox: Path, tmp_path: Path):
    paths = _paths(sandbox, tmp_path)
    _project(paths)
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    root = await store.submit(Job(kind="project_step", payload={"project": "pantry", "_stages": _specs()}))
    await store.mark_waiting(root)
    await _stage(store, root, 0, Status.DONE, finished=time.time() - 500)
    dev = await _stage(store, root, 1, Status.RUNNING)
    await store.event(dev.id, "progress", {"message": "✏️ editing ProductController.java"})
    board.add_note(paths, "pantry", "use 409 for duplicates")  # no ticket: pinned to the one in progress
    board.add_note(paths, "pantry", "QA must check ports", ticket="qa-v1-1", author="Claude")

    data = await board.build(paths, store, "pantry")
    by_id = {t["id"]: t for t in data["tickets"]}
    assert [t["id"] for t in data["tickets"]] == ["env-v1", "P-1", "P-2", "P-3", "qa-v1-1", "fix-v1-1",
                                                  "approve-verify-v1"]
    assert by_id["env-v1"]["column"] == "done"
    assert by_id["P-1"]["column"] == "done" and any(e["source"] == "progress" for e in by_id["P-1"]["logs"])
    assert by_id["P-2"]["column"] == "progress" and by_id["P-2"]["state"] == "running"
    assert any("ProductController" in e["text"] for e in by_id["P-2"]["logs"])
    assert [n["text"] for n in by_id["P-2"]["notes"]] == ["use 409 for duplicates"]
    assert by_id["P-2"]["notes"][0]["pinned"] is True
    assert by_id["P-3"]["column"] == "todo"
    assert by_id["qa-v1-1"]["kind"] == "qa" and by_id["qa-v1-1"]["notes"][0]["author"] == "Claude"
    assert by_id["fix-v1-1"]["kind"] == "bugfix"
    assert [c["label"] for c in data["columns"]] == ["To do", "In progress", "Waiting for approval", "Completed",
                                                     "Failed / cancelled"]


async def test_review_issues_become_the_fix_ticket_and_gate_waits_for_owner(sandbox: Path, tmp_path: Path):
    paths = _paths(sandbox, tmp_path)
    project = _project(paths, state="awaiting_verification")
    (Path(project.dir) / ".law" / "PLAN.md").write_text(PLAN.replace("- [ ]", "- [x]"))
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    root = await store.submit(Job(kind="project_step", payload={"project": "pantry", "_stages": _specs()}))
    await store.finish(root, Status.DONE, result={})
    review = {"score": 3, "issues": ["db port 5432 on 0.0.0.0"], "summary": "ok"}
    for i in range(4):
        await _stage(store, root, i, Status.DONE, finished=time.time() - 100 + i,
                     result={"review": review} if i == 2 else {},
                     payload={"_carry": {"review": review}} if i == 3 else {})
    await _stage(store, root, 4, Status.DONE, finished=time.time(), result={"answer": "Is it good?"})

    by_id = {t["id"]: t for t in (await board.build(paths, store, "pantry"))["tickets"]}
    assert "db port 5432" in by_id["fix-v1-1"]["details"]
    assert any(e["source"] == "review" and "Score 3/5" in e["text"] for e in by_id["qa-v1-1"]["logs"])
    gate = by_id["approve-verify-v1"]
    assert gate["column"] == "approval" and gate["details"] == "Is it good?"

    project.log("allgood")
    project.state = "done"
    Projects(paths).save(project)
    gate = {t["id"]: t for t in (await board.build(paths, store, "pantry"))["tickets"]}["approve-verify-v1"]
    assert gate["column"] == "done" and gate["state"] == "All good"


async def test_a_later_run_supersedes_a_cancelled_one(sandbox: Path, tmp_path: Path):
    paths = _paths(sandbox, tmp_path)
    _project(paths)
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    first = await store.submit(Job(kind="project_step", payload={"project": "pantry", "_stages": _specs()}))
    await store.finish(first, Status.CANCELLED, error="cancelled by user")
    await _stage(store, first, 0, Status.CANCELLED)
    second = await store.submit(Job(kind="project_step", payload={"project": "pantry", "_stages": _specs()}))
    await store.mark_waiting(second)
    await _stage(store, second, 0, Status.DONE, finished=time.time())
    by_id = {t["id"]: t for t in (await board.build(paths, store, "pantry"))["tickets"]}
    assert by_id["env-v1"]["column"] == "done"


@pytest.fixture()
def client(sandbox: Path, tmp_path: Path):
    paths = _paths(sandbox, tmp_path)
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    app = create_app(paths, store=store, resolve=lambda j: j)
    with TestClient(app) as c:
        yield c, paths, store


def test_notes_api_add_list_delete_and_to_agent(client):
    c, paths, _ = client
    project = _project(paths)
    assert c.get("/board").json() == [{"id": "pantry", "name": "Pantry", "state": "developing", "version": 1}]
    r = c.post("/board/pantry/notes", json={"text": "  check the PEM path ", "ticket": "P-2", "to_agent": True})
    assert r.status_code == 200 and r.json()["text"] == "check the PEM path"
    assert (Path(project.dir) / ".law" / "NOTES.md").read_text().strip() == "(on P-2) check the PEM path"
    p2 = next(t for t in c.get("/board/pantry").json()["tickets"] if t["id"] == "P-2")
    assert [n["text"] for n in p2["notes"]] == ["check the PEM path"]
    assert c.post("/board/pantry/notes", json={"text": " "}).status_code == 422
    assert c.post("/board/nope/notes", json={"text": "x"}).status_code == 404
    assert c.delete(f"/board/pantry/notes/{r.json()['id']}").status_code == 200
    assert c.delete(f"/board/pantry/notes/{r.json()['id']}").status_code == 404
    assert c.get("/board/nope").status_code == 404


@pytest.mark.parametrize("state,action", [("awaiting_go", "go"), ("awaiting_verification", "allgood")])
def test_approve_submits_the_owners_decision_once(client, state, action):
    c, paths, store = client
    _project(paths, state)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    paths.env_file.write_text("LAW_TELEGRAM_USER_IDS=42\n")
    assert c.get("/board/pantry").json()["project"]["approve"] == action
    r = c.post("/board/pantry/approve")
    assert r.status_code == 201 and r.json()["action"] == action
    job = asyncio.run(store.require(r.json()["job"]))
    assert job.kind == "project_step" and job.source == "telegram" and job.reply_to["chat_id"] == 42
    assert job.payload == {"project": "pantry", "action": action, "note": "", "chat": 42}
    assert c.post("/board/pantry/approve").status_code == 409  # its job is live: a double click does nothing
    assert c.get("/board/pantry").json()["project"]["approve"] is None


def test_approve_refuses_a_project_not_at_a_gate(client):
    c, paths, _ = client
    _project(paths, "developing")
    assert c.get("/board/pantry").json()["project"]["approve"] is None
    assert c.post("/board/pantry/approve").status_code == 409
    assert c.post("/board/nope/approve").status_code == 404


def test_delete_project_removes_jobs_notes_and_record(client):
    c, paths, store = client
    project = _project(paths)
    board.add_note(paths, "pantry", "hello")
    root = c.portal.call(store.submit, Job(kind="project_step", payload={"project": "pantry", "_stages": _specs()}))
    c.portal.call(store.event, root.id, "progress", {"message": "x"})
    r = c.delete("/board/pantry")
    assert r.status_code == 409 and "cancel it first" in r.json()["detail"]  # a job is running

    c.portal.call(store.request_cancel, root.id)
    r = c.delete("/board/pantry?code=true")
    assert r.status_code == 200 and r.json()["jobs"] == 1
    assert c.portal.call(store.get, root.id) is None and c.portal.call(store.events, root.id) == []
    assert not Path(project.dir).exists() and Path(r.json()["trashed"]).is_relative_to(paths.trash)
    assert board.notes(paths, "pantry") == [] and c.get("/board").json() == []


async def test_delete_never_trashes_a_folder_outside_the_projects_root(sandbox: Path, tmp_path: Path):
    paths = _paths(sandbox, tmp_path)
    outside = tmp_path / "elsewhere"
    (outside / ".law").mkdir(parents=True)
    Projects(paths).save(Project(id="x", name="X", dir=str(outside), summary="s", details="d"))
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    with pytest.raises(ValueError, match="not a project folder"):
        await board.delete_project(paths, store, "x", code=True)
    assert outside.is_dir() and Projects(paths).get("x").id == "x"


def test_a_plans_other_sections_show_their_tickets() -> None:
    """Seen 2026-11-27: the environment check's T-ENV-1..7 sat in PLAN.md under their own section and on no board."""
    from law.board import plan_tickets, task_sections

    plan = ("## Build version 1\n### M1 Core\n- [x] DB-1 Schema\n\n## Task 2026-11-25 Environment check\n"
            "- [x] T-ENV-1 Record tool versions\n- [ ] T-ENV-3 Only if a tool failed: install it\n")
    sections = task_sections(plan)
    assert [title for title, _ in sections] == ["Task 2026-11-25 Environment check"]
    found = plan_tickets(sections[0][1])
    assert [(t["id"], t["done"]) for t in found] == [("T-ENV-1", True), ("T-ENV-3", False)]


def test_qa_and_fix_rounds_and_bugs_get_estimates(tmp_path: Path) -> None:
    """Seen 2026-11-27: the QA round, the fix rounds and every BUG-n card on the tech trial's board showed no time."""
    folder = tmp_path / "doc"
    (folder / ".law").mkdir(parents=True)
    (folder / ".law" / "BUGS.md").write_text(
        "# Bugs\n## BUG-1 · open · editor · 2026-11-27 16:38\nLong sentences in 7.1 [est 40m]\nSeverity: major\n"
        "## BUG-2 · open · editor · 2026-11-27 16:38\nWrong anchor [est 10m]\nSeverity: minor\n"
        "## BUG-3 · verified · editor · 2026-11-27 16:38\nTypo [est 5m]\nSeverity: minor\n")
    project = Project(id="doc", name="Doc", dir=str(folder), summary="s", details="d")
    now = 1_800_000_000.0
    qa1 = board.Ticket("qa-v1-1", "QA review round 1", "qa", "Build v1", 1)
    qa1.column, qa1.started = "progress", now - 3600
    qa1.log(now - 1200, "agent", '🧐 editor: section 2/3 "7.2 Balances"')  # 2 of 4 units in 40 min
    rounds = [qa1, *(board.Ticket(i, i, k, "Build v1", n) for n, (i, k) in enumerate(
        [("fix-v1-1", "bugfix"), ("qa-v1-2", "qa"), ("fix-v1-2", "bugfix"), ("qa-v1-3", "qa")], start=2))]
    bug_cards = [board.Ticket(b, b, "bug", "Bugs", 10 + n) for n, b in enumerate(["BUG-1", "BUG-2", "BUG-3"])]
    counted, later = board._round_items(LawPaths(repo=tmp_path / "repo", home=tmp_path / "LAW", user_home=tmp_path), project, [*rounds, *bug_cards], now)
    by_id = {i.id: i for i in counted}
    assert list(by_id) == ["qa-v1-1", "fix-v1-1", "qa-v1-2"]  # the running round, the next fix and its retest
    assert by_id["qa-v1-1"].expect == 4800 and "2 of 4 units" in by_id["qa-v1-1"].basis
    assert by_id["fix-v1-1"].expect == 3000  # the two open bugs' 40 + 10 min; the verified one is done
    assert by_id["qa-v1-2"].expect == 4800
    assert later["qa-v1-3"]["if_needed"] and "fix-v1-2" not in later  # no finished fix round to go by yet
    assert later["BUG-1"]["expect"] == 2400 and "BUG-3" not in later
    assert bug_cards[0].title == "Long sentences in 7.1" and bug_cards[0].est == 2400


def test_a_first_qa_round_is_timed_by_the_record_else_the_typical_ticket(tmp_path: Path) -> None:
    """Seen 2026-12-05: HabitSpend's first QA round (a code project: no section units) had no time, so the dashboard
    showed no finish for the project."""
    paths = LawPaths(repo=tmp_path / "repo", home=tmp_path / "LAW", user_home=tmp_path)
    folder = tmp_path / "app"
    (folder / ".law").mkdir(parents=True)
    project = Project(id="app", name="App", dir=str(folder), summary="s", details="d")
    now = 1_800_000_000.0
    dev = []
    for n, minutes in enumerate([30, 50, 40]):
        t = board.Ticket(f"H-{n}", f"H-{n}", "dev", "Build v1", n)
        t.column, t.started, t.finished = "done", now - 10_000, now - 10_000 + minutes * 60
        dev.append(t)
    qa1 = board.Ticket("qa-v1-1", "QA review round 1", "qa", "Build v1", 10)
    qa1.column, qa1.started = "progress", now - 600
    fix1 = board.Ticket("fix-v1-1", "fix", "bugfix", "Build v1", 11)
    counted, _ = board._round_items(paths, project, [*dev, qa1, fix1], now)
    first = {i.id: i for i in counted}["qa-v1-1"]
    assert first.expect == 2400 and "typical ticket" in first.basis  # the median ticket: 40 min

    # A finished round goes into LAW's record; the next project's first round takes it from there.
    done = board.Ticket("qa-v1-1", "QA review round 1", "qa", "Build v1", 10)
    done.column, done.started, done.finished = "done", now - 5400, now - 1800
    board._round_items(paths, project, [*dev, done], now)
    other = Project(id="other", name="Other", dir=str(folder), summary="s", details="d")
    qa2 = board.Ticket("qa-v1-1", "QA review round 1", "qa", "Build v1", 10)
    qa2.column, qa2.started = "progress", now - 60
    counted, _ = board._round_items(paths, other, [qa2], now)
    assert counted[0].expect == 3600 and "earlier projects (1)" in counted[0].basis


async def test_a_retried_stage_starts_at_its_first_attempt(sandbox: Path, tmp_path: Path):
    """Seen 2026-11-28: a job keeps only its latest attempt's start, so the fix round showed 15:09 (its third attempt)
    after eight hours of fixing, and its own-rate estimate came out hours short."""
    import json as _json

    paths = _paths(sandbox, tmp_path)
    _project(paths)
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    root = await store.submit(Job(kind="project_step", payload={"project": "pantry", "_stages": _specs()}))
    fix = await _stage(store, root, 3, Status.RUNNING)
    first = time.time() - 8 * 3600
    for t, attempt in ((first, 1), (first + 4 * 3600, 2)):
        await store.r.rpush(f"law:events:{fix.id}", _json.dumps({"t": t, "job": fix.id, "event": "started",
                                                                  "data": {"attempt": attempt}}))
    by_id = {t["id"]: t for t in (await board.build(paths, store, "pantry"))["tickets"]}
    assert by_id["fix-v1-1"]["started"] == pytest.approx(first)


def test_an_earlier_task_lists_open_steps_are_superseded(tmp_path: Path) -> None:
    """Seen 2026-11-28: the fix round wrote T-BUG-13..18, started over with T2-1..9, and both sat in To do."""
    folder = tmp_path / "doc"
    (folder / ".law").mkdir(parents=True)
    (folder / ".law" / "PLAN.md").write_text(
        "## Build version 1\n### M1\n- [x] D-1 Write\n\n## Task 2026-11-25 Environment check\n- [x] T-ENV-1 Check\n"
        "- [ ] T-ENV-3 Only if it failed\n\n## Task 2026-11-28 Fix round\n- [ ] T2-1 Fix the quotes\n")
    tickets: dict[str, board.Ticket] = {}
    board._task_tickets(Project(id="doc", name="Doc", dir=str(folder), summary="s", details="d"), tickets)
    assert (tickets["T-ENV-3"].column, tickets["T-ENV-3"].state) == ("done", "skipped (a later list replaced it)")
    assert tickets["T-ENV-1"].column == "done" and tickets["T2-1"].column == "todo"
