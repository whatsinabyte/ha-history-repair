"""Edits made directly to a counter's running total, and their log.

A total can be wrong while every reading is right, so there is no state to
correct. Home Assistant shifts the totals itself; this keeps what was done, so
that it can be undone. The log is a file in the app's own folder, written
before Home Assistant is asked for anything.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, replace

from hr_models import StatisticsRow

LOG_FILENAME = "total_adjustments.json"


@dataclass(frozen=True)
class Adjustment:
    id: int
    entity_id: str
    hour_ts: float
    start_ts: float  # from where Home Assistant shifted the totals
    old_change: float
    new_change: float
    unit: str | None
    created_at: float
    created_by: str
    undone_at: float | None = None

    @property
    def amount(self) -> float:
        return self.new_change - self.old_change


def start_of_jump(short_term: list[StatisticsRow], hour_ts: float, amount: float) -> float:
    """Where in the hour to shift from: the 5-minute step the edit takes away.

    Shifting from the start of the hour would leave the 5-minute totals with an
    equal and opposite jump. Without 5-minute rows, the hour is all there is.
    """
    best_ts, best = hour_ts, 0.0
    previous: float | None = None
    for row in short_term:
        if row.sum is None:
            continue
        if previous is not None and row.start_ts >= hour_ts:
            step = float(row.sum) - previous
            # Positive for a step that goes against the edit.
            against = -step if amount > 0 else step
            if against > best:
                best_ts, best = row.start_ts, against
        previous = float(row.sum)
    return best_ts


class AdjustmentLog:
    """The adjustments made, newest last. Failing to write is an error."""

    def __init__(self, state_dir: str) -> None:
        self._path = os.path.join(state_dir, LOG_FILENAME)
        self._lock = threading.Lock()

    def entries(self) -> list[Adjustment]:
        try:
            with open(self._path, encoding="utf-8") as handle:
                return [Adjustment(**entry) for entry in json.load(handle)]
        except FileNotFoundError:
            return []

    def _write(self, entries: list[Adjustment]) -> None:
        tmp = f"{self._path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump([asdict(e) for e in entries], handle, indent=2)
        os.replace(tmp, self._path)

    def add(self, adjustment: Adjustment) -> Adjustment:
        with self._lock:
            entries = self.entries()
            saved = replace(adjustment, id=max((e.id for e in entries), default=0) + 1)
            self._write([*entries, saved])
            return saved

    def remove(self, adjustment_id: int) -> None:
        with self._lock:
            self._write([e for e in self.entries() if e.id != adjustment_id])

    def mark_undone(self, adjustment_id: int, when: float) -> None:
        with self._lock:
            self._write(
                [replace(e, undone_at=when) if e.id == adjustment_id else e for e in self.entries()]
            )
