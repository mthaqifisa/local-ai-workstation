"""The queue on a real Valkey (PROMPT.md §4 "Queue & scheduler"): a private valkey-server on a free port with LAW's
persistence settings (append-only file), never the live one. 30 mixed jobs at once, priorities, model swaps, a
worker killed mid-job, a cancel, and a Valkey restart with the queue intact."""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from law.queue.jobs import Job, Priority, Status
from law.queue.scheduler import Capacity
from law.queue.store import JobStore
from law.queue.worker import Context, Done, Fatal, Worker

pytestmark = pytest.mark.integration
VALKEY = shutil.which("valkey-server") or "/opt/homebrew/bin/valkey-server"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Server:
    def __init__(self, folder: Path) -> None:
        self.folder, self.port, self.proc = folder, _free_port(), None

    def start(self) -> None:
        self.proc = subprocess.Popen([VALKEY, "--bind", "127.0.0.1", "--port", str(self.port), "--dir",
                                      str(self.folder), "--appendonly", "yes", "--save", ""],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            time.sleep(0.05)
        raise RuntimeError("valkey-server did not start")

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()  # SIGTERM: Valkey flushes its append-only file, as on a reboot
            self.proc.wait(timeout=10)
            self.proc = None


@pytest.fixture
def valkey(tmp_path: Path) -> Iterator[Server]:
    if not Path(VALKEY).exists():
        pytest.skip("valkey-server is not installed")
    server = Server(tmp_path)
    server.start()
    yield server
    server.stop()


@pytest.fixture
async def store(valkey: Server) -> AsyncIterator[JobStore]:
    s = JobStore.connect(f"redis://127.0.0.1:{valkey.port}/0")
    yield s
    await s.close()


RESOURCES = {"ask": ("llm:a", "heavy", 30.0), "judge": ("llm:j", "heavy", 30.0), "tts": ("tts", "light", 1.0),
             "search": ("", "none", 0.0), "boom": ("llm:a", "heavy", 30.0), "bad": ("", "none", 0.0),
             "slow": ("llm:a", "heavy", 30.0)}


def resolve(job: Job) -> Job:
    job.resource, job.lane, job.mem_gb = RESOURCES[job.kind]  # type: ignore[assignment]
    return job


class Models:
    def __init__(self) -> None:
        self.loads: list[str] = []

    async def prepare(self, resource: str, resident: str | None) -> None:
        self.loads.append(resource)


def worker(store: JobStore, models: Models | None = None, order: list[str] | None = None) -> Worker:
    tries: dict[str, int] = {}

    async def run(ctx: Context) -> Done:
        if order is not None:
            order.append(f"{ctx.job.kind}:{int(ctx.job.priority)}")
        await asyncio.sleep(0)
        return Done({"ok": ctx.job.kind})

    async def boom(ctx: Context) -> Done:
        tries[ctx.job.id] = tries.get(ctx.job.id, 0) + 1
        if tries[ctx.job.id] < 2:
            raise RuntimeError("model crashed")
        return Done({"ok": "boom"})

    async def bad(ctx: Context) -> Done:
        raise Fatal("file not found")

    async def slow(ctx: Context) -> Done:
        for _ in range(300):
            ctx.check_cancel()
            await asyncio.sleep(0.01)
        return Done({"ok": "slow"})

    handlers: dict[str, Any] = {"ask": run, "judge": run, "tts": run, "search": run, "boom": boom, "bad": bad,
                                "slow": slow}
    return Worker(store, handlers, Capacity(budget_gb=48), resolve, models)


async def test_thirty_mixed_jobs_from_three_channels(store: JobStore) -> None:
    models, order = Models(), []
    kinds = ["ask", "judge", "tts", "search", "boom", "bad"]
    jobs = []
    for i in range(30):
        kind = kinds[i % len(kinds)]
        prio = Priority.INTERACTIVE if i % 3 == 0 else Priority.BATCH
        source = ("telegram", "cli", "api")[i % 3]
        jobs.append(await store.submit(resolve(Job(kind=kind, priority=prio, source=source))))
    await worker(store, models, order).drain()
    final = {j.id: await store.require(j.id) for j in jobs}
    assert all(final[j.id].status == (Status.FAILED if j.kind == "bad" else Status.DONE) for j in jobs)
    assert all(final[j.id].attempts == 2 for j in jobs if j.kind == "boom")  # retried once, then done
    heavy = [o for o in order if o.split(":")[0] in {"ask", "judge"}]
    first_batch = next(i for i, o in enumerate(heavy) if o.endswith(f":{int(Priority.BATCH)}"))
    assert all(o.endswith(f":{int(Priority.INTERACTIVE)}") for o in heavy[:first_batch])
    # two heavy models in two priority classes: at most 4 loads, plus 2 slack (§4: optimal + 2)
    assert len([r for r in models.loads if r.startswith("llm:")]) <= 6, models.loads


async def test_a_killed_worker_and_a_cancel(store: JobStore) -> None:
    slow = await store.submit(resolve(Job(kind="slow")))
    first = worker(store)
    await first.schedule_once()
    for t in first.tasks.values():  # kill -9: the tasks vanish, Valkey still lists the job as running
        t.cancel()
    await asyncio.gather(*first.tasks.values(), return_exceptions=True)
    assert slow.id in await store.running_ids()
    second = worker(store)
    assert await second.recover() == 1
    other = await store.submit(resolve(Job(kind="slow")))
    await second.schedule_once()
    await store.request_cancel(other.id)
    await second.drain()
    assert (await store.require(slow.id)).status == Status.DONE
    assert (await store.require(other.id)).status == Status.CANCELLED


async def test_the_queue_survives_a_valkey_restart(valkey: Server) -> None:
    store = JobStore.connect(f"redis://127.0.0.1:{valkey.port}/0")
    waiting = [await store.submit(resolve(Job(kind="ask", payload={"n": n}))) for n in range(5)]
    await store.close()
    valkey.stop()  # a reboot
    valkey.start()
    store = JobStore.connect(f"redis://127.0.0.1:{valkey.port}/0")
    try:
        assert {j.id for j in await store.history(50)} >= {j.id for j in waiting}
        await worker(store).drain()
        assert {(await store.require(j.id)).status for j in waiting} == {Status.DONE}
    finally:
        await store.close()
