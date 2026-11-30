"""How long each pipeline step really took, kept across projects, so steps no planner estimates (a proposal's
research, its sections, its review, the tickets) still get a countdown on the board (owner 2026-11-30: the proposal
showed no times).

A step is keyed by its job kind and spec (`task_work:proposal.section`). The board records every finished step it
shows in ~/LAW/data/stage-times.jsonl (once per job, so the record survives the job history's retention and a
scrapped project) and reads the median per key back. A running proposal is timed by its own pace first (its
finished sections stand for the ones still to write), then by this record. Steps that run no model and have no
record yet count as the small figure in QUICK_S, said so on the card.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

from law.paths import LawPaths

QUICK_S = {"proposal_check": 120.0, "proposal_render": 300.0, "proposal_mail": 60.0}  # no model; seconds to minutes


def key(kind: str, ref: str | None) -> str:
    return f"{kind}:{ref}" if ref else kind


class StageTimes:
    def __init__(self, paths: LawPaths) -> None:
        self.file: Path = paths.data / "stage-times.jsonl"

    def load(self) -> list[dict[str, object]]:
        try:
            lines = self.file.read_text().splitlines()
        except OSError:
            return []
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue  # a line cut by a crash mid-write
        return rows

    def record(self, rows: list[dict[str, object]]) -> int:
        """Append the finished steps not yet recorded (by job id). Returns how many were new."""
        seen = {r.get("job") for r in self.load()}
        new = [r for r in rows if r.get("job") and r["job"] not in seen and float(str(r.get("seconds", 0))) > 0]
        if new:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            cut = self.file.exists() and not self.file.read_bytes().endswith(b"\n") and self.file.stat().st_size > 0
            with self.file.open("a") as f:
                if cut:
                    f.write("\n")  # a line cut by a crash stays alone, unread, instead of spoiling this one
                for r in new:
                    f.write(json.dumps(r) + "\n")
        return len(new)

    def typical(self) -> dict[str, tuple[float, int]]:
        """Per step key: the median time it took and how many runs that rests on."""
        took: dict[str, list[float]] = {}
        for r in self.load():
            took.setdefault(str(r.get("key")), []).append(float(str(r.get("seconds"))))
        return {k: (statistics.median(v), len(v)) for k, v in took.items()}
