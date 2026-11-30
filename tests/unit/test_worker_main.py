"""The worker process: how it is wired (handlers, capacity, restart flag), the retention prune, and a clean stop."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import fakeredis
import pytest

from law import worker_main
from law.install.steps import WORKER_RESTART_FLAG
from law.paths import LawPaths
from law.queue.jobs import Job, Status
from law.queue.store import JobStore

REPO = Path(__file__).resolve().parents[2]


def _paths(sandbox: Path) -> LawPaths:
    return LawPaths(repo=REPO, home=sandbox / "LAW", user_home=sandbox)


def test_the_worker_has_every_handler_and_the_restart_flag(sandbox: Path) -> None:
    worker, store = worker_main.build_worker(_paths(sandbox))
    for kind in ("ask", "task_work", "task_review", "project_new", "image", "proposal"):
        assert kind in worker.handlers
    assert worker.restart_flag == _paths(sandbox).state / WORKER_RESTART_FLAG
    asyncio.run(store.close())


async def test_retention_prunes_old_finished_jobs_only(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from law import storage

    asked: list[int] = []
    monkeypatch.setattr(storage, "prune_sessions", lambda paths, days: asked.append(days) or 0)  # opencode's own
    store = JobStore(fakeredis.FakeAsyncRedis(decode_responses=True))
    old = await store.submit(Job(kind="search", created=time.time() - 400 * 86400))  # history is by creation
    old.status = Status.DONE
    await store.save(old)
    running = await store.submit(Job(kind="search", created=time.time() - 400 * 86400))
    running.status = Status.RUNNING  # live: never pruned, however old
    await store.save(running)
    fresh = await store.submit(Job(kind="search"))
    jobs, sessions = await worker_main.prune_once(_paths(sandbox), store)
    assert jobs == 1 and sessions == 0 and asked and asked[0] > 0
    assert await store.get(old.id) is None and await store.get(fresh.id) is not None
    assert await store.get(running.id) is not None
    await store.close()


async def test_a_failing_prune_never_stops_the_worker(sandbox: Path, monkeypatch: pytest.MonkeyPatch,
                                                      caplog: pytest.LogCaptureFixture) -> None:
    rounds: list[int] = []

    async def broken(paths: Any, store: Any) -> tuple[int, int]:
        rounds.append(1)
        raise OSError("disk full")

    async def stop_after_two(seconds: float) -> None:
        if len(rounds) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(worker_main, "prune_once", broken)
    monkeypatch.setattr(worker_main.asyncio, "sleep", stop_after_two)
    with pytest.raises(asyncio.CancelledError):
        await worker_main._prune_forever(_paths(sandbox), None)  # type: ignore[arg-type]
    assert len(rounds) == 2 and "retention prune failed" in caplog.text


async def test_run_stops_the_pruner_and_closes_the_store(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []

    class Worker:
        def stop(self) -> None: ...

        async def run(self) -> None:
            await asyncio.sleep(0)

    class Store:
        async def close(self) -> None:
            closed.append(True)

    async def idle(paths: Any, store: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(worker_main, "build_worker", lambda paths: (Worker(), Store()))
    monkeypatch.setattr(worker_main, "_prune_forever", idle)
    await worker_main._run(_paths(sandbox))
    assert closed == [True]
