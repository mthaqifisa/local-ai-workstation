"""Valkey-backed durable job store.

Keys (all prefixed `law:`):
  job:<id>        JSON of the Job (source of truth for one job)
  queued          ZSET id -> enqueued time (jobs waiting to start)
  running         ZSET id -> lease expiry (crash recovery: expired leases are requeued)
  waiting         SET of pipeline roots waiting for stages
  held            SET of jobs the owner put on hold (pipeline roots and their parked stages)
  dead            ZSET id -> time (exhausted retries)
  history         ZSET id -> created time (every job, for `law jobs`)
  events:<id>     LIST of progress events (replayable)
  wake            Pub/Sub channel nudging the worker
  resident        STRING: model currently held by the heavy lane
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as aioredis

from law.queue.jobs import Job, Status

P = "law:"

LEASE_S = 60.0
EVENT_KEEP = 500


class JobStore:
    def __init__(self, client: aioredis.Redis) -> None:
        self.r = client

    @classmethod
    def connect(cls, url: str) -> JobStore:
        return cls(aioredis.from_url(url, decode_responses=True))

    async def close(self) -> None:
        await self.r.aclose()

    # ---- basic CRUD -------------------------------------------------------
    async def save(self, job: Job) -> None:
        await self.r.set(f"{P}job:{job.id}", job.model_dump_json())

    async def get(self, job_id: str) -> Job | None:
        raw = await self.r.get(f"{P}job:{job_id}")
        return Job.model_validate_json(raw) if raw else None

    async def require(self, job_id: str) -> Job:
        job = await self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    # ---- lifecycle -------------------------------------------------------
    async def submit(self, job: Job, *, held: bool = False) -> Job:
        """Queue a job; `held` files it on hold straight away (the next stage of a pipeline that is on hold)."""
        job.status = Status.HELD if held else Status.QUEUED
        job.enqueued = time.time()
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            if held:
                pipe.sadd(f"{P}held", job.id)
            else:
                pipe.zadd(f"{P}queued", {job.id: job.enqueued})
            pipe.zadd(f"{P}history", {job.id: job.created})
            await pipe.execute()
        await self.event(job.id, "held" if held else "queued", {"kind": job.kind, "priority": int(job.priority)})
        await self.r.publish(f"{P}wake", job.id)
        return job

    async def queued(self) -> list[Job]:
        ids = await self.r.zrange(f"{P}queued", 0, -1)
        jobs = [await self.get(str(i)) for i in ids]
        return [j for j in jobs if j is not None]

    async def running_ids(self) -> list[str]:
        return [str(x) for x in await self.r.zrange(f"{P}running", 0, -1)]

    async def live(self) -> list[Job]:
        """Every queued, running and waiting job, however old: a project's pipeline can run for days while hundreds
        of newer jobs push it out of the recent history."""
        ids = {str(x) for x in await self.r.zrange(f"{P}queued", 0, -1)}
        ids |= set(await self.running_ids())
        ids |= {str(x) for x in await self.r.smembers(f"{P}waiting")}
        ids |= {str(x) for x in await self.r.smembers(f"{P}held")}
        jobs = [await self.get(i) for i in sorted(ids)]
        return [j for j in jobs if j is not None]

    async def claim(self, job: Job) -> bool:
        """Move a job from queued to running. False if another claimer won or it vanished."""
        removed = await self.r.zrem(f"{P}queued", job.id)
        if not removed:
            return False
        job.status = Status.RUNNING
        job.started = time.time()
        job.attempts += 1
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            pipe.zadd(f"{P}running", {job.id: time.time() + LEASE_S})
            await pipe.execute()
        await self.event(job.id, "started", {"attempt": job.attempts})
        return True

    async def heartbeat(self, job_id: str) -> None:
        await self.r.zadd(f"{P}running", {job_id: time.time() + LEASE_S}, xx=True)

    async def finish(self, job: Job, status: Status, *, result: dict[str, Any] | None = None,
                     error: str | None = None) -> None:
        job.status = status
        job.finished = time.time()
        job.result = result
        job.error = error
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            pipe.zrem(f"{P}running", job.id)
            pipe.zrem(f"{P}queued", job.id)
            pipe.srem(f"{P}waiting", job.id)
            pipe.srem(f"{P}held", job.id)
            if status == Status.DEAD:
                pipe.zadd(f"{P}dead", {job.id: time.time()})
            await pipe.execute()
        await self.event(job.id, status.value, {"error": error} if error else (result or {}))
        await self.r.publish(f"{P}wake", job.id)
        if job.parent is None:
            await self._resume_held_by(job.id)

    async def requeue(self, job: Job, reason: str) -> None:
        """Return a running job to the queue (crash, retryable error). Keeps its original age."""
        job.status = Status.QUEUED
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            pipe.zrem(f"{P}running", job.id)
            pipe.zadd(f"{P}queued", {job.id: job.enqueued})
            await pipe.execute()
        await self.event(job.id, "requeued", {"reason": reason})
        await self.r.publish(f"{P}wake", job.id)

    async def mark_waiting(self, job: Job) -> None:
        job.status = Status.WAITING
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            pipe.zrem(f"{P}running", job.id)
            pipe.srem(f"{P}held", job.id)
            pipe.sadd(f"{P}waiting", job.id)
            await pipe.execute()
        await self.event(job.id, "waiting", {})

    async def forget_dead(self, job_id: str) -> None:
        """A dead job is being run again: it leaves the dead list."""
        await self.r.zrem(f"{P}dead", job_id)

    async def expired_leases(self, now: float | None = None) -> list[str]:
        return [str(x) for x in await self.r.zrangebyscore(f"{P}running", "-inf", now or time.time())]

    async def request_cancel(self, job_id: str) -> Job:
        job = await self.require(job_id)
        if job.status.terminal:
            return job
        job.cancel_requested = True
        await self.save(job)
        if job.status in {Status.WAITING, Status.HELD}:  # a pipeline: stop the stage that is running for it
            for child in await self.children(job.id):
                await self.request_cancel(child.id)
        if job.status in {Status.QUEUED, Status.WAITING, Status.HELD}:
            await self.finish(job, Status.CANCELLED, error="cancelled by user")
        else:
            await self.r.publish(f"{P}cancel", job_id)
        return job

    # ---- on hold (owner 2026-12-17: hold, resume and "run now" from Console → Agents) ------------------------------
    async def park(self, job: Job, reason: str = "on hold") -> None:
        """Put a job on hold: out of the queue (or off the worker), its place in line and its work kept."""
        job.status = Status.HELD
        job.hold_requested = False
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            pipe.zrem(f"{P}running", job.id)
            pipe.zrem(f"{P}queued", job.id)
            pipe.srem(f"{P}waiting", job.id)
            pipe.sadd(f"{P}held", job.id)
            await pipe.execute()
        await self.event(job.id, "held", {"reason": reason})
        await self.r.publish(f"{P}wake", job.id)

    async def held(self) -> list[Job]:
        jobs = [await self.get(str(i)) for i in await self.r.smembers(f"{P}held")]
        return [j for j in jobs if j is not None]

    async def root_of(self, job_id: str) -> Job:
        job = await self.require(job_id)
        return await self.require(job.parent) if job.parent else job

    async def hold(self, job_id: str, by: str | None = None) -> Job:
        """Hold a request (a step is held through its request). Queued: it leaves the queue. Running: the worker
        stops it and files it on hold. A pipeline: its current step is held with it, and no next step starts.
        `by`: the job it makes way for ("Run now"); it resumes by itself when that job ends."""
        job = await self.root_of(job_id)
        if job.status.terminal or job.status is Status.HELD:
            return job
        job.held_by = by
        reason = f"making way for {by}" if by else "held by the owner"
        if job.status is Status.RUNNING:
            job.hold_requested = True
            await self.save(job)
            await self.event(job.id, "progress", {"message": f"⏸ holding: {reason}"})
            await self.r.publish(f"{P}cancel", job.id)
            return job
        children = await self.children(job.id) if job.status is Status.WAITING else []
        await self.park(job, reason)
        for child in children:
            if child.status is Status.QUEUED:
                await self.park(child, reason)
            elif child.status is Status.RUNNING:
                child.hold_requested = True
                await self.save(child)
                await self.r.publish(f"{P}cancel", child.id)
        return job

    async def _requeue_held(self, job: Job) -> None:
        job.status = Status.QUEUED
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(f"{P}job:{job.id}", job.model_dump_json())
            pipe.srem(f"{P}held", job.id)
            pipe.zadd(f"{P}queued", {job.id: job.enqueued})  # its old place in line
            await pipe.execute()
        await self.event(job.id, "resumed", {})
        await self.r.publish(f"{P}wake", job.id)

    async def resume(self, job_id: str) -> Job:
        """Take a request off hold: it goes back to its place in the queue (a pipeline, at the step it was on)."""
        job = await self.root_of(job_id)
        if job.status is not Status.HELD:
            raise ValueError(f"{job.id} is {job.status.value}, not on hold")
        job.held_by = None
        if job.payload.get("_stages"):
            await self.mark_waiting(job)
            await self.event(job.id, "progress", {"message": "▶ resumed"})
            for child in await self.children(job.id):
                if child.status is Status.HELD:
                    child.urgent = job.urgent
                    await self._requeue_held(child)
        else:
            await self._requeue_held(job)
        return job

    async def run_now(self, job_id: str) -> Job:
        """Run a request before everything else: hold the requests that are running now (they resume by themselves
        when this one ends), take it off hold if it was held, and put it first in the queue."""
        target = await self.root_of(job_id)
        if target.status.terminal:
            raise ValueError(f"{target.id} is {target.status.value}")
        for other in await self.live():
            if other.parent is None and other.id != target.id and await self._running(other):
                await self.hold(other.id, by=target.id)
        target = await self.require(target.id)
        target.urgent = True
        await self.save(target)
        if target.status is Status.HELD:
            await self.resume(target.id)
        for child in await self.children(target.id) if target.payload.get("_stages") else []:
            if child.status is Status.QUEUED:
                child.urgent = True
                await self.save(child)
        await self.event(target.id, "progress", {"message": "⏩ run now: first in the queue"})
        await self.r.publish(f"{P}wake", target.id)
        return await self.require(target.id)

    async def _running(self, job: Job) -> bool:
        """Is this request doing work now (not a chat answer sharing the model, which ends by itself)?"""
        if job.payload.get("share_model"):
            return False
        if job.status is Status.RUNNING:
            return True
        return job.status is Status.WAITING and any(c.status is Status.RUNNING for c in await self.children(job.id))

    async def _resume_held_by(self, job_id: str) -> None:
        for held in await self.held():
            if held.parent is None and held.held_by == job_id:
                await self.resume(held.id)

    # ---- events ----------------------------------------------------------
    async def event(self, job_id: str, kind: str, data: dict[str, Any]) -> None:
        payload = json.dumps({"t": time.time(), "job": job_id, "event": kind, "data": data})
        async with self.r.pipeline(transaction=False) as pipe:
            pipe.rpush(f"{P}events:{job_id}", payload)
            pipe.ltrim(f"{P}events:{job_id}", -EVENT_KEEP, -1)
            pipe.publish(f"{P}events", payload)
            await pipe.execute()

    async def events(self, job_id: str) -> list[dict[str, Any]]:
        return [json.loads(e) for e in await self.r.lrange(f"{P}events:{job_id}", 0, -1)]

    async def follow(self, job_id: str, poll_s: float = 0.5) -> AsyncIterator[dict[str, Any]]:
        """Yield every event of a job (history first), until the job is terminal."""
        seen = 0
        while True:
            items = await self.r.lrange(f"{P}events:{job_id}", seen, -1)
            for raw in items:
                seen += 1
                yield json.loads(raw)
            job = await self.get(job_id)
            if job is None or (job.status.terminal and not items):
                return
            await asyncio.sleep(poll_s)

    # ---- resident model & history ---------------------------------------
    async def set_resident(self, resource: str | None) -> None:
        if resource:
            await self.r.set(f"{P}resident", resource)
        else:
            await self.r.delete(f"{P}resident")

    async def resident(self) -> str | None:
        value = await self.r.get(f"{P}resident")
        return str(value) if value else None

    async def history(self, limit: int = 20) -> list[Job]:
        ids = await self.r.zrevrange(f"{P}history", 0, limit - 1)
        jobs = [await self.get(str(i)) for i in ids]
        return [j for j in jobs if j is not None]

    async def prune(self, older_than: float, keep: frozenset[str] = frozenset()) -> int:
        """Delete finished jobs created before `older_than` with their progress logs. Live jobs, the stages of
        a pipeline that is still live (a retry needs them), and the pipelines in `keep` with their stages are kept.
        Returns how many were deleted."""
        deleted = 0
        for raw in await self.r.zrangebyscore(f"{P}history", 0, older_than):
            job_id = str(raw)
            job = await self.get(job_id)
            if job is not None and not job.status.terminal:
                continue
            if job_id in keep or (job is not None and job.parent in keep):
                continue
            if job is not None and job.parent:
                root = await self.get(job.parent)
                if root is not None and not root.status.terminal:
                    continue
            async with self.r.pipeline(transaction=True) as pipe:
                pipe.delete(f"{P}job:{job_id}", f"{P}events:{job_id}")
                pipe.zrem(f"{P}history", job_id)
                pipe.zrem(f"{P}dead", job_id)
                await pipe.execute()
            deleted += 1
        return deleted

    async def delete(self, job_id: str) -> None:
        """Remove a job and its progress log everywhere (a deleted project's history)."""
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.delete(f"{P}job:{job_id}", f"{P}events:{job_id}")
            for zset in ("history", "dead", "queued", "running"):
                pipe.zrem(f"{P}{zset}", job_id)
            pipe.srem(f"{P}waiting", job_id)
            pipe.srem(f"{P}held", job_id)
            await pipe.execute()

    async def children(self, root_id: str) -> list[Job]:
        out = []
        for job in await self.history(limit=1000):
            if job.parent == root_id:
                out.append(job)
        return sorted(out, key=lambda j: j.stage)

