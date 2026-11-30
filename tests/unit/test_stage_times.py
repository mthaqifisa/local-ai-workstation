"""Countdowns for the steps before the owner's Go (owner 2026-11-30: the proposal showed no times): a proposal's
own pace, LAW's record of earlier runs, and plain "no record yet" where neither exists."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any

import fakeredis

from law import board, stage_times
from law.paths import LawPaths
from law.projects import Project, Projects
from law.queue.jobs import Job, Status
from law.queue.store import JobStore

REPO = Path(__file__).resolve().parents[2]
SECTION = "task_work:proposal.section"


def _paths(sandbox: Path, tmp_path: Path) -> LawPaths:
    repo = tmp_path / "repo"
    shutil.copytree(REPO / "settings", repo / "settings")
    paths = LawPaths(repo=repo, home=sandbox / "LAW", user_home=sandbox)
    folder = paths.projects / "habit"
    (folder / ".law").mkdir(parents=True)
    project = Project(id="habit", name="Habit", dir=str(folder), summary="s", details="d", state="proposing")
    Projects(paths).save(project)
    return paths


def _specs() -> list[dict[str, Any]]:
    base = {"project": "habit", "version": 1}
    section = {"kind": "task_work", "payload": {**base, "spec_ref": "proposal.section"}}
    return [{"kind": "task_translate", "payload": {**base, "spec_ref": "proposal.write"}},
            {"kind": "task_work", "payload": {**base, "spec_ref": "proposal.research"}},
            section, section, section,
            {"kind": "proposal_check", "payload": base},
            {"kind": "task_review", "payload": {**base, "spec_ref": "proposal.fixrules"}},
            {"kind": "task_fix", "payload": {**base, "spec_ref": "proposal.fixrules"}},
            {"kind": "proposal_render", "payload": base},
            {"kind": "proposal_mail", "payload": base},
            {"kind": "project_tickets", "payload": base},
            {"kind": "project_gate", "payload": {"project": "habit", "gate": "proposal"}}]


async def _run(store: JobStore, now: float, took: dict[int, float], running: dict[int, float]) -> Job:
    """A proposal pipeline: stages in `took` finished in that many seconds, those in `running` started that long ago."""
    root = await store.submit(Job(kind="project_step", payload={"project": "habit", "_stages": _specs()}))
    root.status = Status.WAITING
    await store.save(root)
    clock = now - sum(took.values()) - sum(running.values())
    for i, secs in [*took.items(), *running.items()]:
        spec = root.payload["_stages"][i]
        job = Job(kind=spec["kind"], payload=spec["payload"], parent=root.id, stage=i,
                  status=Status.DONE if i in took else Status.RUNNING, started=clock,
                  finished=clock + secs if i in took else None)
        clock += secs
        await store.save(job)
        await store.r.zadd("law:history", {job.id: job.created})
    return root


def _eta(data: dict[str, Any], tid: str) -> dict[str, Any]:
    return next(t["eta"] for t in data["tickets"] if t["id"] == tid)


async def test_a_running_proposal_is_timed_by_its_own_sections(sandbox: Path, tmp_path: Path) -> None:
    paths = _paths(sandbox, tmp_path)
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    now = time.time()
    await _run(store, now, {0: 60, 1: 600, 2: 300, 3: 500}, {4: 100})
    data = await board.build(paths, store, "habit")
    write = _eta(data, "proposal-v1")
    # the third section at the median of the two written (400 s, 100 already spent) plus the check's two minutes
    assert abs(write["due"] - (now + 300 + 120)) < 5
    assert "2 of 3 sections written" in write["basis"] and "no model" in write["basis"]
    assert _eta(data, "proposal-v1-deliver")["expect"] == 360  # render and mail: no model, a few minutes
    assert "no record yet for 2" in _eta(data, "proposal-v1-qa")["basis"]
    assert "no record yet for 1" in _eta(data, "tickets-v1")["basis"]
    assert _eta(data, "approve-proposal-v1") == {}  # the owner's answer is not estimated
    record = stage_times.StageTimes(paths)
    assert sorted(r["key"] for r in record.load()) == sorted(
        ["task_translate:proposal.write", "task_work:proposal.research", SECTION, SECTION])
    await board.build(paths, store, "habit")
    assert len(record.load()) == 4  # recorded once per job


async def test_the_record_of_earlier_runs_times_the_steps_a_new_proposal_has_not_reached(sandbox: Path,
                                                                                        tmp_path: Path) -> None:
    paths = _paths(sandbox, tmp_path)
    stage_times.StageTimes(paths).record([
        {"job": "a1", "key": "task_review:proposal.fixrules", "seconds": 900},
        {"job": "a2", "key": "task_fix:proposal.fixrules", "seconds": 1200},
        {"job": "a3", "key": "task_fix:proposal.fixrules", "seconds": 1800},
        {"job": "a4", "key": "project_tickets", "seconds": 240}])
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    await _run(store, time.time(), {0: 60, 1: 600, 2: 300}, {3: 50})
    data = await board.build(paths, store, "habit")
    qa = _eta(data, "proposal-v1-qa")
    assert qa["expect"] == 900 + 1500 and "record of earlier runs (2 at most per step)" in qa["basis"]
    assert _eta(data, "tickets-v1")["expect"] == 240
    assert data["project"]["eta"]["unknown"] == 0


def test_the_record_skips_repeats_zero_times_and_cut_lines(tmp_path: Path) -> None:
    paths = LawPaths(repo=tmp_path / "repo", home=tmp_path / "LAW", user_home=tmp_path)
    record = stage_times.StageTimes(paths)
    assert record.typical() == {}
    assert record.record([{"job": "j1", "key": "k", "seconds": 10}, {"job": "j2", "key": "k", "seconds": 0}]) == 1
    assert record.record([{"job": "j1", "key": "k", "seconds": 10}, {"job": "j3", "key": "k", "seconds": 30}]) == 1
    with record.file.open("a") as f:
        f.write('{"job": "j4", "key"')  # a write cut by a crash
    assert record.typical() == {"k": (20.0, 2)}
    assert record.record([{"job": "j5", "key": "k", "seconds": 50}]) == 1
    assert record.typical() == {"k": (30.0, 3)}  # the new line was not glued to the cut one
    assert stage_times.key("task_work", "proposal.section") == SECTION and stage_times.key("proposal_check", None) == \
        "proposal_check"
