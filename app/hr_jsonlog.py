"""Reading and writing the add-on's small JSON state files safely.

A power cut can leave a file empty or half written, and the file is read on the way into
the overview, so a damaged one must not take the overview down. It is set aside under a
new name (the entries in it can still be recovered by hand) and treated as empty, and
writes go to a temporary file that is flushed to disk before it replaces the old one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, TypeVar

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")


def read_entries(path: str, build: Callable[[dict[str, Any]], T]) -> list[T]:
    """The entries in a JSON list file.

    A file that is not a valid list is set aside and read as empty. One entry that cannot
    be built (an extra key from another version, say) is left out and the rest are kept;
    the file as it was is copied aside first, once, so the entry is not lost when the
    file is next written.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        raw = json.loads(text)
        if not isinstance(raw, list):
            raise TypeError("not a list")
    except FileNotFoundError:
        return []
    except (ValueError, TypeError) as err:
        # Only a file that was read and is not valid is set aside. A failure to read
        # at all (too many open files, an I/O error) says nothing about the contents,
        # and moving a good file away would lose the log, so that error is raised.
        aside = f"{path}.damaged-{time.time_ns()}"
        try:
            os.replace(path, aside)
        except OSError:
            aside = "(it could not be moved)"
        _LOGGER.warning(
            "%s could not be read (%s), so it is treated as empty. The old file is kept as %s.",
            os.path.basename(path),
            err,
            aside,
        )
        return []

    built: list[T] = []
    skipped = 0
    for entry in raw:
        try:
            built.append(build(entry))
        except (ValueError, TypeError, KeyError):
            skipped += 1
    if skipped:
        aside = (
            f"{path}.damaged-{hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()[:10]}"
        )
        try:
            if not os.path.exists(aside):
                shutil.copyfile(path, aside)
        except OSError:
            aside = "(it could not be copied)"
        _LOGGER.warning(
            "%d entr%s in %s could not be read and %s left out. The file as it was is kept as %s.",
            skipped,
            "y" if skipped == 1 else "ies",
            os.path.basename(path),
            "is" if skipped == 1 else "are",
            aside,
        )
    return built


def write_entries(path: str, entries: list[Any]) -> None:
    """Write dataclass entries as a JSON list, replacing the old file only once complete."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump([asdict(e) for e in entries], handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
