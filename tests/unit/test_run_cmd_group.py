"""run_cmd stops the whole process group of a command it stops (seen 2026-12-05: a cancelled QA session's test run
went on for 10 minutes and crashed the next run on the same simulator)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from law.handlers.base import run_cmd
from law.queue.worker import Cancelled


async def test_a_cancelled_command_takes_its_children_with_it(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    cancel = asyncio.Event()

    async def progress(*_: Any, **__: Any) -> None:
        return None

    ctx = SimpleNamespace(cancel_event=cancel, progress=progress)
    script = f"sleep 300 & echo $! > {pid_file}; wait"

    async def cancel_soon() -> None:
        for _ in range(200):  # the child's pid is written within a moment
            if pid_file.exists() and pid_file.read_text().strip():
                break
            await asyncio.sleep(0.05)
        cancel.set()

    with pytest.raises(Cancelled):
        await asyncio.gather(run_cmd(ctx, ["bash", "-c", script], timeout_s=30), cancel_soon())  # type: ignore[arg-type]
    child = int(pid_file.read_text())
    await asyncio.sleep(0.2)
    assert not psutil.pid_exists(child) or psutil.Process(child).status() == psutil.STATUS_ZOMBIE
