"""Levels a user has accepted for a sensor, so they stop being listed.

An EV charger really does draw 7 kW. Pressing "not a problem" on one such hour
says that anything up to that level is ordinary for that sensor; it is a
decision the user takes, kept in a file in the app's own folder, and undone by
resetting it.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass

LOG_FILENAME = "accepted_levels.json"


@dataclass(frozen=True)
class AcceptedLevel:
    entity_id: str
    low: float
    high: float
    created_at: float
    created_by: str

    def covers(self, value: float) -> bool:
        return self.low <= value <= self.high


class AcceptedLevels:
    """The accepted range of each sensor. Failing to write is an error."""

    def __init__(self, state_dir: str) -> None:
        self._path = os.path.join(state_dir, LOG_FILENAME)
        self._lock = threading.Lock()

    def entries(self) -> dict[str, AcceptedLevel]:
        try:
            with open(self._path, encoding="utf-8") as handle:
                return {e["entity_id"]: AcceptedLevel(**e) for e in json.load(handle)}
        except FileNotFoundError:
            return {}

    def _write(self, entries: dict[str, AcceptedLevel]) -> None:
        tmp = f"{self._path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump([asdict(e) for e in entries.values()], handle, indent=2)
        os.replace(tmp, self._path)

    def accept(self, entity_id: str, value: float, when: float, who: str) -> AcceptedLevel:
        """Take this value, and everything between it and zero, as ordinary."""
        with self._lock:
            entries = self.entries()
            before = entries.get(entity_id)
            low = min(value, 0.0, before.low if before else 0.0)
            high = max(value, 0.0, before.high if before else 0.0)
            entries[entity_id] = AcceptedLevel(entity_id, low, high, when, who)
            self._write(entries)
            return entries[entity_id]

    def reset(self, entity_id: str) -> None:
        with self._lock:
            entries = self.entries()
            entries.pop(entity_id, None)
            self._write(entries)
