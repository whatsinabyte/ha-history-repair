"""The SQLite adapter is shared by every request thread of the running app.

gunicorn serves requests on four threads from one adapter instance. One sqlite3
connection used by several threads at once interleaves their statements, so a read
can fail with an API-misuse error and a write can start a transaction inside another
thread's. These tests use a small file of their own, so they run without a recorder
schema.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from hr_config import SQLiteConfig
from hr_sqlite import SQLiteAdapter


@pytest.fixture
def adapter(tmp_path: Path) -> Any:
    path = tmp_path / "threads.db"
    setup = sqlite3.connect(path)
    # Home Assistant's recorder runs in WAL mode, where readers never wait for a writer.
    # In the default rollback-journal mode a committing writer blocks them for longer than
    # the adapter's short busy timeout, which says nothing about the adapter.
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
    setup.commit()
    setup.close()
    made = SQLiteAdapter(SQLiteConfig(path=str(path), lock_wait_timeout=20))
    yield made
    made.close()


def _in_threads(count: int, work: Any) -> list[BaseException]:
    errors: list[BaseException] = []
    barrier = threading.Barrier(count)

    def run(index: int) -> None:
        barrier.wait()
        try:
            work(index)
        except BaseException as err:  # noqa: BLE001 - the point is to collect every failure
            errors.append(err)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return errors


class TestOneConnectionPerThread:
    def test_a_thread_keeps_its_own_connection(self, adapter: Any) -> None:
        mine = adapter._connection()
        assert adapter._connection() is mine
        seen: list[Any] = []
        thread = threading.Thread(target=lambda: seen.append(adapter._connection()))
        thread.start()
        thread.join()
        assert seen[0] is not mine

    def test_concurrent_writers_all_succeed_and_none_is_lost(self, adapter: Any) -> None:
        def write(index: int) -> None:
            for n in range(25):
                with adapter._transaction() as cur:
                    cur.execute("INSERT INTO items (label) VALUES (?)", (f"{index}-{n}",))

        assert _in_threads(4, write) == []
        with adapter._cursor() as cur:
            assert cur.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 100

    def test_reads_run_cleanly_beside_a_writer(self, adapter: Any) -> None:
        def work(index: int) -> None:
            for n in range(60):
                if index == 0:
                    with adapter._transaction() as cur:
                        cur.execute("INSERT INTO items (label) VALUES (?)", (str(n),))
                else:
                    with adapter._cursor() as cur:
                        rows = cur.execute("SELECT id, label FROM items").fetchall()
                        assert all(row["id"] is not None for row in rows)

        assert _in_threads(4, work) == []

    def test_a_reader_never_sees_another_threads_uncommitted_row(self, adapter: Any) -> None:
        inside = threading.Event()
        release = threading.Event()
        counts: list[int] = []

        def writer() -> None:
            with adapter._transaction() as cur:
                cur.execute("INSERT INTO items (label) VALUES ('pending')")
                inside.set()
                release.wait(timeout=10)

        thread = threading.Thread(target=writer)
        thread.start()
        assert inside.wait(timeout=10)
        with adapter._cursor() as cur:
            counts.append(cur.execute("SELECT COUNT(*) FROM items").fetchone()[0])
        release.set()
        thread.join()
        assert counts == [0]

    def test_close_lets_every_thread_reconnect(self, adapter: Any) -> None:
        first = adapter._connection()
        adapter.close()
        again = adapter._connection()
        assert again is not first
        with adapter._cursor() as cur:
            assert cur.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
