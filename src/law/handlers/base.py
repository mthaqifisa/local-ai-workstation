"""Shared runtime for handlers: settings, LLM client and safe subprocess execution."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from law import registry, roles
from law.llm import LLM
from law.paths import LawPaths
from law.queue.worker import Cancelled, Context, Fatal


@dataclass
class Runtime:
    paths: LawPaths
    reg: registry.Registry
    roles: roles.Roles
    llm: LLM

    @classmethod
    def load(cls, paths: LawPaths) -> Runtime:
        reg = registry.load(paths.registry_file)
        return cls(paths, reg, roles.load(paths.settings / "roles.yaml"),
                   LLM(f"http://127.0.0.1:{reg.ports.llm_public}/v1"))

    def model_id(self, role_name: str) -> str:
        return self.reg.model_for_role(self.roles.get(role_name).model_role).id


class Stalled(Exception):
    """The command produced no work (per `is_work`) for `stall_s` seconds and was stopped. Carries its output."""

    def __init__(self, output: str, idle_s: float) -> None:
        super().__init__(f"no progress for {idle_s / 60:.0f} min")
        self.output = output
        self.idle_s = idle_s


STALL_GRACE = 1.8  # a long generation may run to 1.8 x the stall time (25 -> 45 min)

class Steered(Exception):
    """`steer` asked to stop the command and redirect it (e.g. an agent reading library internals). Carries the
    output so far and the message to resume with."""

    def __init__(self, output: str, message: str) -> None:
        super().__init__(message)
        self.output = output
        self.message = message


# Agents emit JSON events that embed whole files; asyncio's 64 KiB default line limit is too small.
MAX_LINE_BYTES = 64 * 1024 * 1024


# Where the worker records each command it starts (one empty file per process group), so a worker that starts after
# one that died stops what the dead one left running (seen 2026-12-06: a killed worker's agent, in its own process
# group, kept working for 50 minutes beside the resumed one). None outside the worker (tests, CLI).
RUNNING_DIR: Path | None = None


def stop_orphans(folder: Path) -> list[int]:
    """Kill the process groups a previous worker recorded and left behind (their leader's parent is launchd).
    Returns the groups stopped."""
    stopped = []
    for entry in folder.glob("*") if folder.is_dir() else []:
        if not entry.is_file():
            continue
        try:
            pid = int(entry.name)
        except ValueError:
            entry.unlink(missing_ok=True)
            continue
        if _orphaned(pid):
            kill_group(pid)
            stopped.append(pid)
        entry.unlink(missing_ok=True)
    return stopped


def _orphaned(pid: int) -> bool:
    try:
        import psutil

        return bool(psutil.Process(pid).ppid() == 1)
    except Exception:  # gone already, or not ours to see
        return False


def kill_group(pid: int) -> None:
    """Kill a process started in its own session and everything in its process group."""
    import os
    import signal

    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:  # not a group leader we own: the process alone
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


async def run_cmd(ctx: Context, cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
                  timeout_s: float = 3600, progress_every: int = 20,
                  describe: Callable[[str], str | None] | None = None,
                  stall_s: float | None = None, is_work: Callable[[str], bool] | None = None,
                  alive: Callable[[], Awaitable[bool]] | None = None,
                  steer: Callable[[str], str | None] | None = None,
                  changed_since: Callable[[float], bool] | None = None) -> str:
    """Run a subprocess and kill it if the job is cancelled. Progress is either every Nth output line or, with
    `describe`, a readable summary of each line it recognises (e.g. an agent's tool calls). With `stall_s`, a
    command that emits no line accepted by `is_work` for that long is stopped and `Stalled` is raised, unless
    `alive()` says the model is generating: then the reply in progress may finish (it often is the file being
    written), up to STALL_GRACE times the stall time; the stop comes after that reply if it saved nothing.
    `steer` sees each described action; a message from it stops the command and raises `Steered` with it."""
    import os
    import time

    # Its own process group, so stopping it stops what it started too (seen 2026-12-05: a cancelled QA session's
    # `bash .law/check.sh` and xcodebuild ran on for 10 minutes and crashed the next run on the same simulator).
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, env={**os.environ, **(env or {})},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=MAX_LINE_BYTES,
        start_new_session=True)

    def kill() -> None:
        kill_group(proc.pid)

    record = RUNNING_DIR / str(proc.pid) if RUNNING_DIR is not None else None
    if record is not None:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.touch()
    lines: list[str] = []
    last_work = last_any = time.monotonic()
    stalled = False
    steered: str | None = None

    async def pump() -> None:
        nonlocal last_work, last_any, steered
        assert proc.stdout
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            lines.append(line)
            if is_work is not None and is_work(line):
                last_work = time.monotonic()
            if describe is not None:
                summary = describe(line)
                if summary:
                    last_any = time.monotonic()  # an action (read, command, edit); the model's prose is not
                    await ctx.progress(summary)
                    if steer is not None and steered is None and (message := steer(summary)):
                        steered = message
                        with contextlib.suppress(ProcessLookupError):
                            kill()
            else:
                last_any = time.monotonic()
                if len(lines) % progress_every == 0:
                    await ctx.progress(line[-200:])

    async def watch_cancel() -> None:
        await ctx.cancel_event.wait()
        with contextlib.suppress(ProcessLookupError):
            kill()

    async def watch_stall() -> None:
        nonlocal stalled, last_work
        assert stall_s is not None
        reply_from: float | None = None  # the last action before the reply we let finish
        while True:
            await asyncio.sleep(min(stall_s / 4, 30.0))
            now = time.monotonic()
            # a file changed on disk by a shell command is work too (the agent's own edit events are not the
            # only way it saves: seen 2026-10-28, 25 min of real edits through python scripts struck as a stall)
            if now - last_work >= stall_s and changed_since is not None and \
                    changed_since(time.time() - (now - last_work)):
                last_work = now
            if now - last_work < stall_s:
                reply_from = None
                continue
            # Past the stall time while the model generates: let that one reply finish (a new action marks its
            # end), within the grace limit. A read loop is stopped right after its current reply.
            if now - last_work < stall_s * STALL_GRACE and alive is not None and await alive():
                if reply_from is None:
                    reply_from = last_any
                if last_any == reply_from:
                    continue
            stalled = True
            with contextlib.suppress(ProcessLookupError):
                kill()
            return

    canceller = asyncio.create_task(watch_cancel())
    staller = asyncio.create_task(watch_stall()) if stall_s else None
    try:
        await asyncio.wait_for(asyncio.gather(pump(), proc.wait()), timeout=timeout_s)
    finally:
        canceller.cancel()
        if staller is not None:
            staller.cancel()
        if proc.returncode is None:  # timeout, cancel or a reader error: never leave the child running
            with contextlib.suppress(ProcessLookupError):
                kill()
            await proc.wait()
        if record is not None:
            record.unlink(missing_ok=True)
    if ctx.cancel_event.is_set():
        raise Cancelled()
    out = "\n".join(lines)
    if steered is not None:
        raise Steered(out, steered)
    if stalled:
        raise Stalled(out, time.monotonic() - last_work)
    if proc.returncode != 0:
        raise Fatal(f"{Path(cmd[0]).name} exited {proc.returncode}: {readable_error(out)}")
    return out


ERROR_MESSAGE = re.compile(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"')
ERROR_CODE = re.compile(r'\\?"(?:omlx_code|code)\\?"\s*:\s*\\?"([a-z_]+)')  # also inside escaped JSON


def readable_error(out: str) -> str:
    """The error a failed command printed, as a person reads it (seen 2026-11-24: Telegram showed 2,000 characters
    of OpenCode's JSON for one sentence from the model server). The error code stays, for LAW to act on."""
    tail = out[-4000:]
    m = ERROR_MESSAGE.search(tail)
    if not m:
        return out[-1500:]
    message = m.group(1).replace('\\"', '"').replace("\\n", " ")
    code = ERROR_CODE.search(tail)
    return message[:600] + (f" [{code.group(1)}]" if code and code.group(1) not in message else "")
