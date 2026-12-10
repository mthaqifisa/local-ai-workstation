"""Autosave coalescing on the API side (R6): at most one write per board per interval.

The board server already sends at most one snapshot a second; this keeps the guarantee even with several board
servers or a burst of retries. A snapshot that arrives inside the window replaces any one already waiting, and is
written when the window ends. A final snapshot (last client left) is written at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("law.draw")

WriteFn = Callable[[str, Any], Awaitable[None]]


@dataclass
class _Slot:
    last_write: float = float("-inf")
    pending: Any = None
    has_pending: bool = False
    timer: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Coalescer:
    def __init__(self, write: WriteFn, interval_s: float = 1.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.write = write
        self.interval_s = interval_s
        self.clock = clock
        self.slots: dict[str, _Slot] = {}

    async def submit(self, board_id: str, doc: Any, *, final: bool = False) -> bool:
        """Save `doc` now or at the end of the board's window. True when written now."""
        slot = self.slots.setdefault(board_id, _Slot())
        wait = slot.last_write + self.interval_s - self.clock()
        if final or wait <= 0:
            if slot.timer is not None:
                slot.timer.cancel()
                slot.timer = None
            slot.pending, slot.has_pending = None, False
            await self._write(board_id, slot, doc)
            return True
        slot.pending, slot.has_pending = doc, True
        if slot.timer is None:
            slot.timer = asyncio.create_task(self._later(board_id, slot, wait))
        return False

    async def _later(self, board_id: str, slot: _Slot, wait: float) -> None:
        await asyncio.sleep(wait)
        slot.timer = None
        if slot.has_pending:
            doc, slot.pending, slot.has_pending = slot.pending, None, False
            try:
                await self._write(board_id, slot, doc)
            except Exception:  # the board shows the error (save_error); the next snapshot retries
                log.exception("delayed save of board %s failed", board_id)

    async def _write(self, board_id: str, slot: _Slot, doc: Any) -> None:
        async with slot.lock:
            slot.last_write = self.clock()
            await self.write(board_id, doc)

    async def flush(self) -> None:
        """Write everything waiting (API shutdown)."""
        for board_id, slot in list(self.slots.items()):
            if slot.timer is not None:
                slot.timer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await slot.timer
                slot.timer = None
            if slot.has_pending:
                doc, slot.pending, slot.has_pending = slot.pending, None, False
                await self._write(board_id, slot, doc)
