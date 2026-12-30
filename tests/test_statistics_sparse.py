"""Sensors that report in ways a five-minute fixture never does, on SQLite.

The scenarios live in `sparse_scenarios`; the MariaDB and PostgreSQL integration suites run
the same list against their own servers. Here each one runs on a private copy of the seeded
SQLite recorder database.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hr_config import SQLiteConfig
from hr_sqlite import SQLiteAdapter
from random_scenarios import SEEDS, run_case
from sparse_scenarios import SCENARIOS, Rig

_CANONICAL = os.environ.get("HR_SQLITE_TEST_DB")

pytestmark = pytest.mark.skipif(not _CANONICAL, reason="HR_SQLITE_TEST_DB is not set")


class SqliteRig(Rig):
    def __init__(self, path: str) -> None:
        super().__init__(f"sensor.sparse_{uuid.uuid4().hex[:8]}")
        self._conn = sqlite3.connect(path)
        self._adapter = SQLiteAdapter(SQLiteConfig(path=path))
        self._adapter.ensure_audit_table()

    def run(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._conn.execute(sql, params)
        self._conn.commit()

    def fetch(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        return self._conn.execute(sql, params).fetchall()

    def many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        self._conn.executemany(sql, rows)
        self._conn.commit()

    def adapter(self) -> SQLiteAdapter:
        return self._adapter

    def close(self) -> None:
        self._adapter.close()
        self._conn.close()


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[SqliteRig]:
    assert _CANONICAL is not None
    target = tmp_path / "ha_test_sparse.db"
    shutil.copyfile(_CANONICAL, target)
    rig = SqliteRig(str(target))
    yield rig
    rig.close()


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__.removeprefix("check_"))
def test_a_sparse_sensor_is_corrected_as_home_assistant_would_have_stored_it(
    rig: SqliteRig, scenario: Any
) -> None:
    scenario(rig)


@pytest.mark.parametrize("seed", SEEDS)
def test_random_sensors_and_corrections_match_a_rebuild(rig: SqliteRig, seed: int) -> None:
    run_case(rig, seed)
