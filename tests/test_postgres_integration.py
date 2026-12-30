"""Integration tests: the real PostgresAdapter against a real PostgreSQL server.

Everything else in the suite runs against FakeAdapter, which reimplements the
adapter's rules rather than its SQL. These tests are the only ones that prove
the SQL itself parses, uses the right column names, and transacts correctly —
and for PostgreSQL specifically, that a set of dialect differences from the
MariaDB original were each handled rather than inherited by accident.

They are skipped unless HR_PG_TEST_DSN points at a disposable database:

    ./dev/postgres.sh start
    .venv-ha-schema/bin/python dev/build_schema.py \\
      --dsn postgresql+psycopg://hatest:hatest@127.0.0.1:5442/ha_test
    .venv-check/bin/python dev/seed_recorder.py \\
      --postgres-dsn postgresql://hatest:hatest@127.0.0.1:5442/ha_test
    HR_PG_TEST_DSN=postgresql://hatest:hatest@127.0.0.1:5442/ha_test \\
      .venv-check/bin/python -m pytest tests/test_postgres_integration.py

Never point HR_PG_TEST_DSN at a live recorder database. These tests write to
states.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any
from urllib.parse import urlparse

import pytest

import hr_corrections
from hr_config import DatabaseConfig
from hr_db import ConcurrentModification, ConnectionFailed, InvalidRange, LockTimeout, NotFound
from hr_models import Quality, SensorType
from random_scenarios import SEEDS, run_case
from sparse_scenarios import SCENARIOS, Rig

psycopg = pytest.importorskip("psycopg")
from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from hr_postgres import PostgresAdapter

TEMPERATURE = "sensor.living_room_temperature"
ENERGY = "sensor.energy_total"
FLAKY = "sensor.flaky_pressure"
DOOR = "binary_sensor.front_door"

_DSN = os.environ.get("HR_PG_TEST_DSN")

pytestmark = pytest.mark.skipif(
    not _DSN, reason="HR_PG_TEST_DSN is not set; see this module's docstring"
)

# Names this suite creates inside the server, made unique per process rather
# than merely per xdist worker: two pytest runs started at once would
# otherwise collide, which is exactly the kind of shared-name race that makes
# a parallel suite intermittently red.
_RUN_TAG = f"{os.environ.get('PYTEST_XDIST_WORKER', 'solo')}_{os.getpid()}"
_BLOCK_FN = f"hr_block_fn_{os.getpid()}"
_BLOCK_TRIGGER = f"hr_block_states_update_{os.getpid()}"

# Databases this suite is willing to write to. It UPDATEs states and DELETEs
# state_corrections, so pointing it at a real recorder would damage real
# history.
_ALLOWED_DB_PREFIX = "ha_test"


def _database_config() -> DatabaseConfig:
    parsed = urlparse(_DSN or "")
    return DatabaseConfig(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 5432,
        name=(parsed.path or "/").lstrip("/"),
        user=parsed.username or "",
        password=parsed.password or "",
    )


def _assert_disposable(config: DatabaseConfig) -> None:
    if not config.name.startswith(_ALLOWED_DB_PREFIX):
        raise AssertionError(
            f"HR_PG_TEST_DSN points at database '{config.name}', which is not a "
            f"disposable test database (expected a name starting with "
            f"'{_ALLOWED_DB_PREFIX}'). These tests write to states and would "
            "damage a real Home Assistant recorder database. Refusing to run."
        )


def _maintenance_connection(base: DatabaseConfig) -> Any:
    """A connection to the server's own 'postgres' database.

    CREATE DATABASE and DROP DATABASE cannot run inside a transaction block,
    and DROP cannot target the database the connection is using — so both go
    through the maintenance database in autocommit mode.
    """
    return psycopg.connect(
        host=base.host,
        port=base.port,
        user=base.user,
        password=base.password,
        dbname="postgres",
        autocommit=True,
    )


def _clone_database(base: DatabaseConfig, target_name: str) -> None:
    """Copy the seeded recorder data into a private database for this worker.

    CREATE DATABASE ... TEMPLATE is PostgreSQL's own whole-database copy, so
    unlike the MariaDB suite there is no table-by-table loop here. It does
    require that nothing else is connected to the template, hence the
    pg_terminate_backend first — safe because _assert_disposable has already
    established this is a throwaway database.

    state_corrections is dropped afterwards rather than skipped during the
    copy: TEMPLATE is all-or-nothing. It belongs to the add-on rather than to
    the recorder, and anything left in the base database — a correction made
    while clicking through the UI against the same server — would otherwise be
    cloned into every worker and break the tests that count corrections.
    """
    conn = _maintenance_connection(base)
    try:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (base.name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{target_name}"')  # nosec B608
        conn.execute(f'CREATE DATABASE "{target_name}" TEMPLATE "{base.name}"')  # nosec B608
    finally:
        conn.close()

    clone = psycopg.connect(
        host=base.host,
        port=base.port,
        user=base.user,
        password=base.password,
        dbname=target_name,
        autocommit=True,
    )
    try:
        clone.execute("DROP TABLE IF EXISTS state_corrections")
    finally:
        clone.close()


@pytest.fixture(scope="session")
def config() -> Iterator[DatabaseConfig]:
    """Connection details for this worker's own copy of the seeded database.

    Under pytest-xdist every worker gets its own clone, because the cleanup
    fixture below reverts and clears *all* corrections — several workers
    sharing one database would delete each other's rows mid-test.
    """
    base = _database_config()
    _assert_disposable(base)

    if not os.environ.get("PYTEST_XDIST_WORKER"):
        # Running serially (-n0, usually to debug one failure): the base
        # database is used directly and nothing else is competing for it.
        yield base
        return

    target = f"{base.name}_{_RUN_TAG}"
    _clone_database(base, target)
    try:
        yield replace(base, name=target)
    finally:
        conn = _maintenance_connection(base)
        try:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (target,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{target}"')  # nosec B608
        finally:
            conn.close()


@pytest.fixture(scope="session")
def db(config: DatabaseConfig) -> PostgresAdapter:
    adapter = PostgresAdapter(config)
    adapter.ensure_audit_table()

    # Start from an empty audit trail. Clones drop state_corrections, but a
    # serial run (-n0) uses the base database directly, where a correction may
    # survive from a UI session against the same server.
    conn = _raw_connection(config)
    try:
        conn.execute("DELETE FROM state_corrections")
    finally:
        conn.close()

    return adapter


@pytest.fixture(autouse=True)
def _undo_writes(db: PostgresAdapter, config: DatabaseConfig) -> Iterator[None]:
    """Put the database back exactly as the test found it.

    Every write this suite makes goes through a correction, and every
    correction records the value it replaced — so the audit table itself is
    the undo log. Reverting from it and then clearing it leaves the seeded
    history untouched for the next test, whatever order they run in.

    The unused `db` parameter is load-bearing: it is what guarantees
    ensure_audit_table has run on this worker's clone. Without it, a test that
    requests only `config` (the wrong-password health check) can be scheduled
    first on a worker, and this teardown then queries a state_corrections
    table that does not exist yet — an ordering-dependent failure that appears
    only in some parallel runs.
    """
    yield

    # Corrections also rewrite the statistics tables, so undoing them by hand
    # is not enough — restore_correction is the only thing that knows how to
    # put both back. Anything it refuses (a test that changed the row behind
    # the add-on's back on purpose) falls through to the manual revert below.
    for correction in db.list_corrections(include_restored=False):
        with contextlib.suppress(ConcurrentModification, NotFound):
            db.restore_correction(correction.id, "test-cleanup")

    conn = _raw_connection(config, autocommit=False)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT state_id, orig_state_value FROM state_corrections WHERE state_id IS NOT NULL"
        )
        for row in cur.fetchall():
            cur.execute(
                "UPDATE states SET state = %s WHERE state_id = %s",
                (row["orig_state_value"], row["state_id"]),
            )
        cur.execute("DELETE FROM state_corrections")
        conn.commit()
    finally:
        conn.close()


def _raw_connection(config: DatabaseConfig, autocommit: bool = True) -> Any:
    return psycopg.connect(
        host=config.host,
        port=config.port,
        user=config.user,
        password=config.password,
        dbname=config.name,
        row_factory=dict_row,
        autocommit=autocommit,
    )


@contextmanager
def _states_updates_blocked(config: DatabaseConfig) -> Iterator[None]:
    """Make every UPDATE on states fail, for the body of the with-block.

    PostgreSQL has no MySQL-style inline SIGNAL, so the trigger calls a
    plpgsql function that raises instead.
    """
    conn = _raw_connection(config)
    try:
        conn.execute(
            f"CREATE OR REPLACE FUNCTION {_BLOCK_FN}() RETURNS trigger AS $$ "  # nosec B608
            "BEGIN RAISE EXCEPTION 'blocked by integration test'; END; "
            "$$ LANGUAGE plpgsql"
        )
        conn.execute(f"DROP TRIGGER IF EXISTS {_BLOCK_TRIGGER} ON states")  # nosec B608
        conn.execute(
            f"CREATE TRIGGER {_BLOCK_TRIGGER} BEFORE UPDATE ON states "  # nosec B608
            f"FOR EACH ROW EXECUTE FUNCTION {_BLOCK_FN}()"
        )
        yield
    finally:
        conn.execute(f"DROP TRIGGER IF EXISTS {_BLOCK_TRIGGER} ON states")  # nosec B608
        conn.execute(f"DROP FUNCTION IF EXISTS {_BLOCK_FN}()")  # nosec B608
        conn.close()


@contextmanager
def _row_locked(config: DatabaseConfig, state_id: int) -> Iterator[None]:
    """Hold a write lock on one states row, as the recorder would."""
    conn = _raw_connection(config, autocommit=False)
    try:
        conn.execute("SELECT state_id FROM states WHERE state_id = %s FOR UPDATE", (state_id,))
        yield
    finally:
        conn.rollback()
        conn.close()


def _first_state_id(db: PostgresAdapter, entity_id: str) -> tuple[int, str]:
    """A real state row from the seeded history, with its current value."""
    entity = db.get_entity(entity_id)
    assert entity.last_updated_ts is not None
    points = db.fetch_states(entity_id, 0, entity.last_updated_ts + 1, limit=5).points
    assert points, f"no seeded states for {entity_id}"
    point = points[0]
    assert point.value is not None
    return point.state_id, point.value


class TestHealth:
    def test_connects_and_reads_a_supported_schema(self, db: PostgresAdapter) -> None:
        report = db.check_health()
        assert report.connected
        assert report.schema_version is not None
        assert report.schema_version >= 28
        assert report.server_version is not None
        assert report.server_version.startswith("PostgreSQL ")
        assert not report.errors

    def test_detects_the_update_privilege(self, db: PostgresAdapter) -> None:
        # has_table_privilege answers this directly, where the MariaDB adapter
        # has to parse a SHOW GRANTS listing.
        assert db.check_health().can_update

    def test_reports_the_audit_table_once_created(self, db: PostgresAdapter) -> None:
        assert db.check_health().audit_table_ready

    def test_ensure_audit_table_is_idempotent(self, db: PostgresAdapter) -> None:
        db.ensure_audit_table()
        db.ensure_audit_table()
        assert db.check_health().audit_table_ready

    def test_a_wrong_password_fails_cleanly(self, config: DatabaseConfig) -> None:
        adapter = PostgresAdapter(replace(config, password="definitely-not-it"))
        report = adapter.check_health()
        assert not report.connected
        assert report.errors

    def test_a_schema_older_than_supported_is_refused(self, config: DatabaseConfig) -> None:
        conn = _raw_connection(config)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(schema_version) AS v FROM schema_changes")
                real_version = cur.fetchone()["v"]
                cur.execute("UPDATE schema_changes SET schema_version = 20")
        finally:
            conn.close()

        try:
            report = PostgresAdapter(config).check_health()
            assert report.connected
            assert not report.ok
            assert report.schema_version == 20
            assert any("too old" in e for e in report.errors)
        finally:
            conn = _raw_connection(config)
            try:
                with conn.cursor() as cur:
                    cur.execute("UPDATE schema_changes SET schema_version = %s", (real_version,))
            finally:
                conn.close()

    def test_a_user_without_update_privilege_reports_no_update(
        self, config: DatabaseConfig
    ) -> None:
        admin = _raw_connection(config)
        role = "hr_readonly_check"
        try:
            with admin.cursor() as cur:
                cur.execute(f"DROP ROLE IF EXISTS {role}")  # nosec B608
                cur.execute(
                    f"CREATE ROLE {role} LOGIN PASSWORD 'readonly-pw'"  # nosec B608
                )
                cur.execute(f"GRANT CONNECT ON DATABASE {config.name} TO {role}")  # nosec B608
                cur.execute(f"GRANT USAGE ON SCHEMA public TO {role}")  # nosec B608
                cur.execute(f"GRANT SELECT ON states TO {role}")  # nosec B608

            readonly_config = replace(config, user=role, password="readonly-pw")
            report = PostgresAdapter(readonly_config).check_health()
            assert report.connected
            assert report.can_update is False
            assert not report.ok
        finally:
            with admin.cursor() as cur:
                cur.execute(f"DROP OWNED BY {role}")  # nosec B608
                cur.execute(f"DROP ROLE IF EXISTS {role}")  # nosec B608
            admin.close()


class TestEntityBrowser:
    def test_lists_the_seeded_entities(self, db: PostgresAdapter) -> None:
        ids = {e.entity_id for e in db.list_entities(limit=100)}
        assert {TEMPERATURE, ENERGY, FLAKY, DOOR} <= ids

    def test_classifies_sensor_types_from_statistics_meta(self, db: PostgresAdapter) -> None:
        # The real point of this test on PostgreSQL: has_mean and has_sum are
        # genuine BOOLEAN columns here, so the sensor-type SQL cannot use the
        # MariaDB adapter's `= 1` integer comparisons.
        assert db.get_entity(TEMPERATURE).sensor_type is SensorType.MEASUREMENT
        assert db.get_entity(ENERGY).sensor_type is SensorType.COUNTER
        assert db.get_entity(DOOR).sensor_type is SensorType.UNKNOWN

    def test_extracts_the_friendly_name_from_the_attributes_json(self, db: PostgresAdapter) -> None:
        # shared_attrs is TEXT, so this is parsed in Python rather than with a
        # SQL-side jsonb cast that would raise on a malformed row.
        assert db.get_entity(TEMPERATURE).friendly_name == "Living Room Temperature"

    def test_a_malformed_attributes_blob_does_not_break_the_listing(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        # The reason friendly_name is not extracted in SQL: `::jsonb` on this
        # row would abort the whole query rather than yield one nameless entity.
        #
        # The original blob is put back explicitly: _undo_writes reverts
        # `states` from the audit trail, which is not a record of anything
        # done to state_attributes, so a corrupted row here would otherwise
        # leak into every test that reads a friendly name afterwards.
        conn = _raw_connection(config)
        try:
            row = conn.execute(
                "SELECT attributes_id, shared_attrs FROM state_attributes "
                "ORDER BY attributes_id LIMIT 1"
            ).fetchone()
            assert row is not None
            try:
                conn.execute(
                    "UPDATE state_attributes SET shared_attrs = 'not json at all' "
                    "WHERE attributes_id = %s",
                    (row["attributes_id"],),
                )
                entities = db.list_entities(limit=100)
                assert len(entities) >= 4
                corrupted = [e for e in entities if e.friendly_name is None]
                assert corrupted, "expected the corrupted row to yield no friendly name"
            finally:
                conn.execute(
                    "UPDATE state_attributes SET shared_attrs = %s WHERE attributes_id = %s",
                    (row["shared_attrs"], row["attributes_id"]),
                )
        finally:
            conn.close()

    def test_reads_the_unit_from_statistics_meta(self, db: PostgresAdapter) -> None:
        assert db.get_entity(TEMPERATURE).unit == "°C"

    def test_reports_the_latest_value(self, db: PostgresAdapter) -> None:
        entity = db.get_entity(TEMPERATURE)
        assert entity.last_value is not None
        assert entity.last_updated_ts is not None

    def test_search_narrows_the_list(self, db: PostgresAdapter) -> None:
        found = db.list_entities(search="energy")
        assert [e.entity_id for e in found] == [ENERGY]

    def test_search_is_case_insensitive(self, db: PostgresAdapter) -> None:
        # PostgreSQL's LIKE is case-sensitive where MySQL's default collation
        # is not, so the adapter uses ILIKE. Without that this returns nothing
        # and the search box appears broken for anything typed in caps.
        assert [e.entity_id for e in db.list_entities(search="ENERGY")] == [ENERGY]

    @pytest.mark.parametrize(
        ("sort", "sort_dir"),
        [
            ("corrections", "asc"),
            ("corrections", "desc"),
            ("last_updated", "asc"),
            ("last_updated", "desc"),
        ],
    )
    def test_equal_sort_keys_are_ordered_by_entity_id_so_paging_is_stable(
        self, db: PostgresAdapter, sort: str, sort_dir: str
    ) -> None:
        whole = db.list_entities(sort=sort, sort_dir=sort_dir, limit=100)
        paged: list[str] = []
        for offset in range(0, len(whole), 2):
            page = db.list_entities(sort=sort, sort_dir=sort_dir, limit=2, offset=offset)
            paged.extend(e.entity_id for e in page)
        assert paged == [e.entity_id for e in whole]
        key = (
            (lambda e: e.correction_count)
            if sort == "corrections"
            else (lambda e: e.last_updated_ts)
        )
        for before, after in itertools.pairwise(whole):
            if key(before) == key(after):
                assert before.entity_id < after.entity_id

    def test_search_wildcards_are_escaped(self, db: PostgresAdapter) -> None:
        # '%' must match a literal per cent sign, not act as a wildcard.
        assert db.list_entities(search="%") == []

    def test_paging_walks_the_whole_list_without_repeats(self, db: PostgresAdapter) -> None:
        total = db.count_entities()
        seen: list[str] = []
        for offset in range(0, total, 2):
            seen.extend(e.entity_id for e in db.list_entities(limit=2, offset=offset))
        assert len(seen) == total
        assert len(set(seen)) == total

    def test_unknown_entity_raises_not_found(self, db: PostgresAdapter) -> None:
        with pytest.raises(NotFound):
            db.get_entity("sensor.does_not_exist")


class TestEntitySortingAndFiltering:
    def test_filters_by_sensor_type(self, db: PostgresAdapter) -> None:
        measurement = {e.entity_id for e in db.list_entities(sensor_type=SensorType.MEASUREMENT)}
        counter = {e.entity_id for e in db.list_entities(sensor_type=SensorType.COUNTER)}
        unknown = {e.entity_id for e in db.list_entities(sensor_type=SensorType.UNKNOWN)}

        assert TEMPERATURE in measurement
        assert ENERGY in counter
        assert DOOR in unknown
        # The three are disjoint: a counter is never also a measurement.
        assert not (measurement & counter)
        assert not (measurement & unknown)

    def test_the_type_filter_counts_agree_with_the_listing(self, db: PostgresAdapter) -> None:
        # count_entities and list_entities build their WHERE separately, so a
        # boolean-expression mistake in one and not the other would show here.
        for sensor_type in SensorType:
            listed = len(db.list_entities(sensor_type=sensor_type, limit=100))
            assert db.count_entities(sensor_type=sensor_type) == listed

    def test_type_filter_and_search_combine(self, db: PostgresAdapter) -> None:
        found = db.list_entities(search="sensor.", sensor_type=SensorType.COUNTER)
        assert [e.entity_id for e in found] == [ENERGY]

    def test_sort_by_entity_id_direction(self, db: PostgresAdapter) -> None:
        ascending = [e.entity_id for e in db.list_entities(sort="entity_id", sort_dir="asc")]
        descending = [e.entity_id for e in db.list_entities(sort="entity_id", sort_dir="desc")]
        assert ascending == sorted(ascending)
        assert descending == list(reversed(ascending))

    def test_sort_by_last_updated_puts_entities_without_states_last(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        # NULLS LAST, in both directions: an entity with no states at all
        # should never lead a "most recently updated" sort.
        conn = _raw_connection(config)
        try:
            conn.execute("INSERT INTO states_meta (entity_id) VALUES ('sensor.no_states_at_all')")
            for direction in ("asc", "desc"):
                ids = [
                    e.entity_id
                    for e in db.list_entities(sort="last_updated", sort_dir=direction, limit=100)
                ]
                assert ids[-1] == "sensor.no_states_at_all", direction
        finally:
            conn.execute("DELETE FROM states_meta WHERE entity_id = 'sensor.no_states_at_all'")
            conn.close()

    def test_sort_by_corrections(self, db: PostgresAdapter) -> None:
        state_id, value = _first_state_id(db, TEMPERATURE)
        db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=value,
            new_value="1.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        ordered = db.list_entities(sort="corrections", sort_dir="desc", limit=100)
        assert ordered[0].entity_id == TEMPERATURE
        assert ordered[0].correction_count == 1


class TestFetchStates:
    def test_returns_rows_in_time_order(self, db: PostgresAdapter) -> None:
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=500).points
        assert points
        assert [p.ts for p in points] == sorted(p.ts for p in points)

    def test_the_seeded_outlier_is_present(self, db: PostgresAdapter) -> None:
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5000).points
        assert any(p.numeric_value == -2000.0 for p in points)

    def test_non_numeric_states_survive_as_none(self, db: PostgresAdapter) -> None:
        points = db.fetch_states(FLAKY, 0, 2_000_000_000, limit=5000).points
        sentinels = [p for p in points if p.value in ("unknown", "unavailable")]
        assert sentinels
        assert all(p.numeric_value is None for p in sentinels)

    def test_the_range_is_half_open(self, db: PostgresAdapter) -> None:
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5000).points
        first, second = points[0], points[1]
        window = db.fetch_states(TEMPERATURE, first.ts, second.ts).points
        assert [p.state_id for p in window] == [first.state_id]

    def test_limit_is_honoured_and_truncation_reported(self, db: PostgresAdapter) -> None:
        series = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=10)
        assert len(series.points) == 10
        assert series.truncated


class TestNewestReadings:
    def test_a_cut_off_range_keeps_the_latest_oldest_first(self, db: PostgresAdapter) -> None:
        every = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=100_000)
        cut = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=10, newest=True)

        assert cut.truncated is True
        assert [p.state_id for p in cut.points] == [p.state_id for p in every.points[-10:]]


class TestServerErrors:
    @pytest.mark.parametrize("kind", ["read", "write"])
    def test_a_dropped_connection_is_a_connection_failure(
        self, db: PostgresAdapter, kind: str
    ) -> None:
        manager = db._cursor if kind == "read" else db._transaction
        with pytest.raises(ConnectionFailed), manager():
            raise psycopg.OperationalError("server closed the connection unexpectedly")

    @pytest.mark.parametrize("kind", ["read", "write"])
    def test_a_lock_error_is_a_lock_timeout(self, db: PostgresAdapter, kind: str) -> None:
        manager = db._cursor if kind == "read" else db._transaction
        with pytest.raises(LockTimeout), manager():
            raise pg_errors.LockNotAvailable("could not obtain lock")


class TestApplyCorrection:
    def test_writes_the_audit_row_and_updates_the_state(self, db: PostgresAdapter) -> None:
        state_id, original = _first_state_id(db, TEMPERATURE)
        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="42.0",
            quality=Quality.SPIKE,
            note="integration",
            created_by="pytest",
        )
        assert correction.original_value == original
        assert correction.corrected_value == "42.0"
        assert correction.quality is Quality.SPIKE
        assert correction.created_by == "pytest"
        # RETURNING, not lastrowid: psycopg has no equivalent.
        assert correction.id > 0

        points = db.fetch_states(TEMPERATURE, correction.state_ts, correction.state_ts + 1).points
        assert points[0].value == "42.0"

    def test_the_corrected_point_is_marked_in_the_graph_data(self, db: PostgresAdapter) -> None:
        state_id, original = _first_state_id(db, TEMPERATURE)
        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="43.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        points = db.fetch_states(TEMPERATURE, correction.state_ts, correction.state_ts + 1).points
        assert points[0].correction_id == correction.id
        assert points[0].original_value == original

    def test_the_entity_correction_count_reflects_it(self, db: PostgresAdapter) -> None:
        before = db.get_entity(TEMPERATURE).correction_count
        state_id, original = _first_state_id(db, TEMPERATURE)
        db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="44.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        assert db.get_entity(TEMPERATURE).correction_count == before + 1

    def test_a_stale_expected_value_is_refused(self, db: PostgresAdapter) -> None:
        state_id, _ = _first_state_id(db, TEMPERATURE)
        with pytest.raises(ConcurrentModification):
            db.apply_correction(
                entity_id=TEMPERATURE,
                state_id=state_id,
                expected_original="not-what-is-stored",
                new_value="45.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )

    def test_a_missing_state_row_is_not_found(self, db: PostgresAdapter) -> None:
        with pytest.raises(NotFound):
            db.apply_correction(
                entity_id=TEMPERATURE,
                state_id=2_000_000_000,
                expected_original=None,
                new_value="46.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )

    def test_a_state_row_belonging_to_another_entity_is_refused(self, db: PostgresAdapter) -> None:
        state_id, _ = _first_state_id(db, ENERGY)
        with pytest.raises(NotFound):
            db.apply_correction(
                entity_id=TEMPERATURE,
                state_id=state_id,
                expected_original=None,
                new_value="47.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )

    def test_a_failing_update_rolls_the_audit_row_back(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        """The guarantee the whole tool rests on (design document 9.9).

        The audit INSERT happens before the states UPDATE; if the UPDATE
        fails, both must disappear together.
        """
        before = len(db.list_corrections())
        state_id, original = _first_state_id(db, TEMPERATURE)

        with _states_updates_blocked(config), pytest.raises(Exception):  # noqa: B017
            db.apply_correction(
                entity_id=TEMPERATURE,
                state_id=state_id,
                expected_original=original,
                new_value="48.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )

        assert len(db.list_corrections()) == before
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5).points
        assert points[0].value == original

    def test_a_row_held_by_another_writer_times_out_cleanly(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        # PostgreSQL surfaces an exceeded lock_timeout as LockNotAvailable
        # (55P03), not as a MySQL error code — the adapter translates it into
        # the same domain error either way.
        state_id, original = _first_state_id(db, TEMPERATURE)
        with _row_locked(config, state_id), pytest.raises(LockTimeout):
            db.apply_correction(
                entity_id=TEMPERATURE,
                state_id=state_id,
                expected_original=original,
                new_value="49.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )

    def test_counter_sensors_are_not_blocked_at_the_adapter_layer(
        self, db: PostgresAdapter
    ) -> None:
        state_id, original = _first_state_id(db, ENERGY)
        correction = db.apply_correction(
            entity_id=ENERGY,
            state_id=state_id,
            expected_original=original,
            new_value="50.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        assert correction.sensor_type is SensorType.COUNTER

    def test_a_reading_that_is_not_a_number_is_never_filled_in(self, db: PostgresAdapter) -> None:
        entity = db.get_entity(FLAKY)
        assert entity.last_updated_ts is not None
        points = db.fetch_states(FLAKY, 0, entity.last_updated_ts + 1).points
        [first, *_] = [p for p in points if p.numeric_value is None]
        assert first.state_id is not None
        with pytest.raises(InvalidRange, match="not a number"):
            db.apply_correction(
                entity_id=FLAKY,
                state_id=first.state_id,
                expected_original=first.value,
                new_value="12.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )
        with pytest.raises(InvalidRange, match="not a number"):
            db.apply_correction(
                entity_id=FLAKY,
                state_id=first.state_id,
                expected_original=None,
                new_value="12.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
            )
        after = db.fetch_states(FLAKY, first.ts, first.ts + 0.001).points
        assert [p.value for p in after] == [first.value]
        assert db.list_corrections() == []

    def test_a_bulk_correction_leaves_readings_that_are_not_numbers_alone(
        self, db: PostgresAdapter
    ) -> None:
        entity = db.get_entity(FLAKY)
        assert entity.last_updated_ts is not None
        everything = db.fetch_states(FLAKY, 0, entity.last_updated_ts + 1).points
        word = next(p for p in everything if p.numeric_value is None)
        start, end = word.ts - 900, word.ts + 900
        before = db.fetch_states(FLAKY, start, end).points
        assert any(p.numeric_value is not None for p in before)
        words = {p.state_id: p.value for p in before if p.numeric_value is None}
        assert words
        preview = db.bulk_correction_preview(FLAKY, start, end)
        assert preview.correctable == sum(1 for p in before if p.numeric_value is not None)
        db.apply_bulk_correction(
            entity_id=FLAKY,
            start_ts=start,
            end_ts=end,
            strategy="constant",
            value="1000.0",
            quality=Quality.FROZEN,
            note=None,
            created_by="pytest",
        )
        after = db.fetch_states(FLAKY, start, end).points
        assert {p.state_id: p.value for p in after if p.state_id in words} == words
        assert all(p.value == "1000.0" for p in after if p.state_id not in words)


class TestRestore:
    def _correct(self, db: PostgresAdapter) -> tuple[int, str]:
        state_id, original = _first_state_id(db, TEMPERATURE)
        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="60.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        return correction.id, original

    def test_puts_the_original_value_back(self, db: PostgresAdapter) -> None:
        correction_id, original = self._correct(db)
        restored = db.restore_correction(correction_id, "pytest")
        assert restored.restored_at is not None
        assert restored.restored_by == "pytest"
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5).points
        assert points[0].value == original

    def test_restoring_twice_is_refused(self, db: PostgresAdapter) -> None:
        correction_id, _ = self._correct(db)
        db.restore_correction(correction_id, "pytest")
        with pytest.raises(ConcurrentModification):
            db.restore_correction(correction_id, "pytest")

    def test_refuses_when_the_row_changed_outside_the_addon(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        correction_id, _ = self._correct(db)
        correction = db.get_correction(correction_id)

        conn = _raw_connection(config)
        try:
            conn.execute(
                "UPDATE states SET state = %s WHERE state_id = %s",
                ("changed-by-someone-else", correction.state_id),
            )
        finally:
            conn.close()

        with pytest.raises(ConcurrentModification):
            db.restore_correction(correction_id, "pytest")

    def test_an_unknown_correction_is_not_found(self, db: PostgresAdapter) -> None:
        with pytest.raises(NotFound):
            db.restore_correction(2_000_000_000, "pytest")

    def test_a_correction_with_no_recorded_state_id_cannot_be_restored(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        # Not reachable through the adapter's own writes today, but the
        # column is nullable and restore_correction must still refuse
        # cleanly rather than crash on a None where it expects an id.
        correction_id, _ = self._correct(db)
        state_id = db.get_correction(correction_id).state_id
        conn = _raw_connection(config)
        try:
            conn.execute(
                "UPDATE state_corrections SET state_id = NULL WHERE id = %s", (correction_id,)
            )
        finally:
            conn.close()

        try:
            with pytest.raises(NotFound, match="no states row recorded"):
                db.restore_correction(correction_id, "pytest")
        finally:
            # Put state_id back so the normal restore-based undo log (the
            # _undo_writes fixture) can find and revert this correction like
            # any other.
            conn = _raw_connection(config)
            try:
                conn.execute(
                    "UPDATE state_corrections SET state_id = %s WHERE id = %s",
                    (state_id, correction_id),
                )
            finally:
                conn.close()

    def test_a_purged_states_row_cannot_be_restored(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        correction_id, _ = self._correct(db)
        correction = db.get_correction(correction_id)

        conn = _raw_connection(config, autocommit=False)
        try:
            row = conn.execute(
                "SELECT * FROM states WHERE state_id = %s", (correction.state_id,)
            ).fetchone()
            assert row is not None
            # _correct() already applied its own correction before this row
            # was captured — restore the pre-correction value, not the
            # corrected one.
            row["state"] = correction.original_value
            conn.execute("DELETE FROM states WHERE state_id = %s", (correction.state_id,))
            conn.commit()
        finally:
            conn.close()

        try:
            with pytest.raises(NotFound, match="purged by the recorder"):
                db.restore_correction(correction_id, "pytest")
        finally:
            conn = _raw_connection(config, autocommit=False)
            try:
                columns = ", ".join(row.keys())
                placeholders = ", ".join(["%s"] * len(row))
                conn.execute(
                    f"INSERT INTO states ({columns}) VALUES ({placeholders})",  # nosec B608
                    list(row.values()),
                )
                conn.execute("DELETE FROM state_corrections WHERE id = %s", (correction_id,))
                conn.commit()
            finally:
                conn.close()


class TestOrphanedCorrections:
    def _correct(self, db: PostgresAdapter) -> tuple[int, int, str]:
        state_id, original = _first_state_id(db, TEMPERATURE)
        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="70.0",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        return correction.id, state_id, original

    def test_a_correction_still_matching_the_database_is_not_orphaned(
        self, db: PostgresAdapter
    ) -> None:
        self._correct(db)
        assert db.find_orphaned_corrections() == []

    def test_a_backup_restore_is_detected_as_orphaned(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        correction_id, state_id, original = self._correct(db)
        conn = _raw_connection(config)
        try:
            # What restoring a pre-correction backup looks like from here.
            conn.execute("UPDATE states SET state = %s WHERE state_id = %s", (original, state_id))
        finally:
            conn.close()
        assert [c.id for c in db.find_orphaned_corrections()] == [correction_id]

    def test_a_purged_states_row_also_counts_as_orphaned(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        # The LEFT JOIN's purpose: a row the recorder deleted outright must
        # not silently vanish from the check.
        correction_id, state_id, _ = self._correct(db)
        conn = _raw_connection(config)
        try:
            conn.execute("DELETE FROM states WHERE state_id = %s", (state_id,))
        finally:
            conn.close()
        assert [c.id for c in db.find_orphaned_corrections()] == [correction_id]

    def test_a_restored_correction_is_never_orphaned(self, db: PostgresAdapter) -> None:
        correction_id, _, _ = self._correct(db)
        db.restore_correction(correction_id, "pytest")
        assert db.find_orphaned_corrections() == []

    def test_dismissing_stops_it_reappearing(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        correction_id, state_id, original = self._correct(db)
        conn = _raw_connection(config)
        try:
            conn.execute("UPDATE states SET state = %s WHERE state_id = %s", (original, state_id))
        finally:
            conn.close()
        assert db.find_orphaned_corrections()

        dismissed = db.dismiss_correction(correction_id, "pytest")
        assert dismissed.dismissed_at is not None
        assert dismissed.dismissed_by == "pytest"
        assert db.find_orphaned_corrections() == []

    def test_dismissing_twice_is_refused(self, db: PostgresAdapter, config: DatabaseConfig) -> None:
        correction_id, state_id, original = self._correct(db)
        conn = _raw_connection(config)
        try:
            conn.execute("UPDATE states SET state = %s WHERE state_id = %s", (original, state_id))
        finally:
            conn.close()
        db.dismiss_correction(correction_id, "pytest")
        with pytest.raises(ConcurrentModification):
            db.dismiss_correction(correction_id, "pytest")

    def test_dismissing_a_restored_correction_is_refused(self, db: PostgresAdapter) -> None:
        correction_id, _, _ = self._correct(db)
        db.restore_correction(correction_id, "pytest")
        with pytest.raises(ConcurrentModification):
            db.dismiss_correction(correction_id, "pytest")

    def test_dismissing_an_unknown_correction_is_not_found(self, db: PostgresAdapter) -> None:
        with pytest.raises(NotFound):
            db.dismiss_correction(2_000_000_000, "pytest")


class TestAuditTrail:
    def _correct(self, db: PostgresAdapter, new_value: str) -> int:
        state_id, original = _first_state_id(db, TEMPERATURE)
        return db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value=new_value,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        ).id

    def test_lists_newest_first(self, db: PostgresAdapter) -> None:
        first = self._correct(db, "80.0")
        db.restore_correction(first, "pytest")
        second = self._correct(db, "81.0")
        assert [c.id for c in db.list_corrections()][:2] == [second, first]

    def test_filters_by_entity(self, db: PostgresAdapter) -> None:
        self._correct(db, "82.0")
        assert db.list_corrections(entity_id="sensor.nothing_here") == []
        assert db.list_corrections(entity_id=TEMPERATURE)

    def test_can_exclude_restored(self, db: PostgresAdapter) -> None:
        correction_id = self._correct(db, "83.0")
        db.restore_correction(correction_id, "pytest")
        assert correction_id not in [c.id for c in db.list_corrections(include_restored=False)]
        assert correction_id in [c.id for c in db.list_corrections(include_restored=True)]

    def test_an_unknown_correction_is_not_found(self, db: PostgresAdapter) -> None:
        with pytest.raises(NotFound):
            db.get_correction(2_000_000_000)


class TestBeforeOnboarding:
    """Every read path has to work before state_corrections exists.

    This is where PostgreSQL differs most sharply from the other two backends:
    a failed statement poisons the entire transaction, so the try/except the
    other adapters use around an optional audit-table query would break
    everything after it. The adapter wraps those in SAVEPOINTs; these tests
    are what prove it.
    """

    @pytest.fixture
    def without_audit_table(self, config: DatabaseConfig) -> Iterator[PostgresAdapter]:
        conn = _raw_connection(config)
        try:
            conn.execute("DROP TABLE IF EXISTS state_corrections")
        finally:
            conn.close()
        adapter = PostgresAdapter(config)
        try:
            yield adapter
        finally:
            adapter.ensure_audit_table()

    def test_list_entities_works_and_reports_no_corrections(
        self, without_audit_table: PostgresAdapter
    ) -> None:
        entities = without_audit_table.list_entities(limit=100)
        assert entities
        assert all(e.correction_count == 0 for e in entities)

    def test_get_entity_works(self, without_audit_table: PostgresAdapter) -> None:
        assert without_audit_table.get_entity(TEMPERATURE).correction_count == 0

    def test_fetch_states_works_with_nothing_marked(
        self, without_audit_table: PostgresAdapter
    ) -> None:
        points = without_audit_table.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=50).points
        assert points
        assert all(p.correction_id is None for p in points)

    def test_bulk_preview_works(self, without_audit_table: PostgresAdapter) -> None:
        preview = without_audit_table.bulk_correction_preview(TEMPERATURE, 0, 2_000_000_000)
        assert preview.total > 0
        assert preview.already_corrected == 0

    def test_health_reports_the_table_as_missing(
        self, without_audit_table: PostgresAdapter
    ) -> None:
        report = without_audit_table.check_health()
        assert report.connected
        assert not report.audit_table_ready
        # The savepoint around the schema-version read is what keeps the rest
        # of the health check working rather than aborting with it.
        assert report.schema_version is not None


class TestStatisticsCorrection:
    def _outlier(self, db: PostgresAdapter) -> tuple[int, str, float]:
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5000).points
        worst = min(points, key=lambda p: p.numeric_value if p.numeric_value is not None else 1e9)
        assert worst.value is not None
        return worst.state_id, worst.value, worst.ts

    def test_the_short_term_bucket_follows_the_correction(self, db: PostgresAdapter) -> None:
        from hr_statistics import SHORT_TERM_SECONDS, bucket_start

        metadata = db.get_statistics_metadata(TEMPERATURE)
        assert metadata is not None
        state_id, original, ts = self._outlier(db)
        start = bucket_start(ts, SHORT_TERM_SECONDS)

        before = db.fetch_statistics(metadata.id, start, start + SHORT_TERM_SECONDS, True)
        assert before and before[0].min is not None
        assert float(before[0].min) < -100

        db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="20.5",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )

        after = db.fetch_statistics(metadata.id, start, start + SHORT_TERM_SECONDS, True)
        assert after and after[0].min is not None
        assert float(after[0].min) > -100

    def test_the_hourly_bucket_follows_too(self, db: PostgresAdapter) -> None:
        from hr_statistics import HOURLY_SECONDS, bucket_start

        metadata = db.get_statistics_metadata(TEMPERATURE)
        assert metadata is not None
        state_id, original, ts = self._outlier(db)
        hour = bucket_start(ts, HOURLY_SECONDS)

        db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="20.5",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )

        after = db.fetch_statistics(metadata.id, hour, hour + HOURLY_SECONDS)
        assert after and after[0].min is not None
        assert float(after[0].min) > -100

    def test_the_audit_row_records_the_previous_statistics(self, db: PostgresAdapter) -> None:
        state_id, original, _ = self._outlier(db)
        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="20.5",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )
        # stats_corrected is a real BOOLEAN column here rather than a
        # TINYINT(1), so this also pins that it round-trips as one.
        assert correction.stats_corrected is True

    def test_restore_puts_the_statistics_back_as_they_were(self, db: PostgresAdapter) -> None:
        from hr_statistics import SHORT_TERM_SECONDS, bucket_start

        metadata = db.get_statistics_metadata(TEMPERATURE)
        assert metadata is not None
        state_id, original, ts = self._outlier(db)
        start = bucket_start(ts, SHORT_TERM_SECONDS)
        before = db.fetch_statistics(metadata.id, start, start + SHORT_TERM_SECONDS, True)[0]

        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="20.5",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )
        db.restore_correction(correction.id, "pytest")

        after = db.fetch_statistics(metadata.id, start, start + SHORT_TERM_SECONDS, True)[0]
        assert after.min == before.min
        assert after.max == before.max
        assert after.mean == before.mean

    def test_a_correction_without_recomputation_leaves_statistics_alone(
        self, db: PostgresAdapter
    ) -> None:
        from hr_statistics import SHORT_TERM_SECONDS, bucket_start

        metadata = db.get_statistics_metadata(TEMPERATURE)
        assert metadata is not None
        state_id, original, ts = self._outlier(db)
        start = bucket_start(ts, SHORT_TERM_SECONDS)
        before = db.fetch_statistics(metadata.id, start, start + SHORT_TERM_SECONDS, True)[0]

        correction = db.apply_correction(
            entity_id=TEMPERATURE,
            state_id=state_id,
            expected_original=original,
            new_value="20.5",
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        assert correction.stats_corrected is False

        after = db.fetch_statistics(metadata.id, start, start + SHORT_TERM_SECONDS, True)[0]
        assert after.min == before.min


class TestCounterCascade:
    def _spike(self, db: PostgresAdapter) -> tuple[int, str, float, str]:
        points = db.fetch_states(ENERGY, 0, 2_000_000_000, limit=5000).points
        spike = max(points, key=lambda p: p.numeric_value if p.numeric_value is not None else -1e9)
        previous = points[points.index(spike) - 1]
        assert spike.value is not None
        assert previous.value is not None
        return spike.state_id, spike.value, spike.ts, previous.value

    def test_the_seeded_counter_has_an_inflated_total(self, db: PostgresAdapter) -> None:
        metadata = db.get_statistics_metadata(ENERGY)
        assert metadata is not None
        hourly = db.fetch_statistics(metadata.id, 0, 2_000_000_000)
        assert hourly[-1].sum is not None
        assert float(hourly[-1].sum) > 50_000

    def test_correcting_the_spike_rewrites_every_later_total(self, db: PostgresAdapter) -> None:
        metadata = db.get_statistics_metadata(ENERGY)
        assert metadata is not None
        state_id, original, _, previous_value = self._spike(db)

        db.apply_correction(
            entity_id=ENERGY,
            state_id=state_id,
            expected_original=original,
            new_value=previous_value,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )

        hourly = db.fetch_statistics(metadata.id, 0, 2_000_000_000)
        assert hourly[-1].sum is not None
        assert float(hourly[-1].sum) < 1_000

    def test_the_rebuilt_chain_never_decreases(self, db: PostgresAdapter) -> None:
        metadata = db.get_statistics_metadata(ENERGY)
        assert metadata is not None
        state_id, original, _, previous_value = self._spike(db)
        db.apply_correction(
            entity_id=ENERGY,
            state_id=state_id,
            expected_original=original,
            new_value=previous_value,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )
        sums = [
            float(r.sum)
            for r in db.fetch_statistics(metadata.id, 0, 2_000_000_000)
            if r.sum is not None
        ]
        assert sums == sorted(sums)

    def test_the_scope_is_knowable_before_committing(self, db: PostgresAdapter) -> None:
        _, _, ts, _ = self._spike(db)
        scope = db.counter_cascade_scope(ENERGY, ts)
        assert scope["hourly"] > 0
        assert scope["short_term"] > 0

    def test_restore_rebuilds_the_original_chain(self, db: PostgresAdapter) -> None:
        metadata = db.get_statistics_metadata(ENERGY)
        assert metadata is not None
        before = db.fetch_statistics(metadata.id, 0, 2_000_000_000)[-1].sum
        assert before is not None

        state_id, original, _, previous_value = self._spike(db)
        correction = db.apply_correction(
            entity_id=ENERGY,
            state_id=state_id,
            expected_original=original,
            new_value=previous_value,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )
        db.restore_correction(correction.id, "pytest")

        after = db.fetch_statistics(metadata.id, 0, 2_000_000_000)[-1].sum
        assert after is not None
        assert abs(float(after) - float(before)) < 0.01

    def test_a_hour_with_no_surviving_short_term_rows_falls_back_to_its_own_chain(
        self, db: PostgresAdapter, config: DatabaseConfig
    ) -> None:
        """Home Assistant purges statistics_short_term after ~10 days but
        keeps the hourly `statistics` table forever, so an old correction can
        land in an hour with no surviving 5-minute rows at all. This is what
        proves the fallback SQL in _recompute_counter_statistics — rebuilding
        the hourly chain from itself rather than from statistics_short_term —
        actually works against real PostgreSQL."""
        from hr_statistics import (
            HOURLY_SECONDS,
            SHORT_TERM_SECONDS,
            CounterBucket,
            bucket_start,
            cascade_sums,
        )

        entity_id = "sensor.bulk_it_purged_hour_fallback_postgres"
        hour1 = 1_780_002_000.0  # aligned to both a 5-minute and an hour boundary
        readings = [
            (hour1, 100.0),
            (hour1 + 300, 110.0),
            (hour1 + 600, 120.0),
            (hour1 + HOURLY_SECONDS, 200.0),
            (hour1 + HOURLY_SECONDS + 300, 210.0),
        ]

        conn = _raw_connection(config)
        try:
            metadata_id = conn.execute(
                "INSERT INTO states_meta (entity_id) VALUES (%s) RETURNING metadata_id",
                (entity_id,),
            ).fetchone()["metadata_id"]
            stats_metadata_id = conn.execute(
                "INSERT INTO statistics_meta "
                "(statistic_id, source, has_sum, mean_type, unit_of_measurement) "
                "VALUES (%s, 'recorder', TRUE, 1, '°C') RETURNING id",
                (entity_id,),
            ).fetchone()["id"]
            state_ids = {}
            for ts, value in readings:
                state_ids[ts] = conn.execute(
                    "INSERT INTO states (metadata_id, state, last_updated_ts, "
                    "last_reported_ts) VALUES (%s, %s, %s, %s) RETURNING state_id",
                    (metadata_id, repr(value), ts, ts),
                ).fetchone()["state_id"]

            starts = sorted({bucket_start(ts, SHORT_TERM_SECONDS) for ts, _ in readings})
            buckets = [
                CounterBucket(
                    start_ts=start, state=next(v for t, v in readings if t == start), sum=None
                )
                for start in starts
            ]
            chained = [CounterBucket(buckets[0].start_ts, buckets[0].state, 0.0)]
            chained.extend(cascade_sums(buckets[1:], buckets[0].state, 0.0))
            for bucket in chained:
                conn.execute(
                    "INSERT INTO statistics_short_term "
                    "(created_ts, metadata_id, start_ts, state, sum) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (bucket.start_ts, stats_metadata_id, bucket.start_ts, bucket.state, bucket.sum),
                )
            hourly: dict[float, CounterBucket] = {}
            for bucket in chained:
                hourly[bucket_start(bucket.start_ts, HOURLY_SECONDS)] = bucket
            for h, b in sorted(hourly.items()):
                conn.execute(
                    "INSERT INTO statistics (created_ts, metadata_id, start_ts, state, sum) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (h, stats_metadata_id, h, b.state, b.sum),
                )

            # The purge: every 5-minute row for the first hour is gone, but
            # its hourly row (and the second hour's short_term rows) remain.
            conn.execute(
                "DELETE FROM statistics_short_term WHERE metadata_id = %s "
                "AND start_ts >= %s AND start_ts < %s",
                (stats_metadata_id, hour1, hour1 + HOURLY_SECONDS),
            )

            db.apply_correction(
                entity_id=entity_id,
                state_id=state_ids[hour1],
                expected_original="100.0",
                new_value="150.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
                recompute_statistics=True,
            )

            hourly_rows = db.fetch_statistics(stats_metadata_id, hour1, hour1 + HOURLY_SECONDS)
            assert len(hourly_rows) == 1
            assert hourly_rows[0].state is not None
            # With no 5-minute rows left and nothing before this hour, the hour is the zero
            # point and its total is what its readings add, as Home Assistant compiles it:
            # 150, then 110 (read as a reset: +110), then 120 (+10).
            assert float(hourly_rows[0].sum) == pytest.approx(120.0)
        finally:
            conn.execute(
                "DELETE FROM statistics WHERE metadata_id IN "
                "(SELECT id FROM statistics_meta WHERE statistic_id = %s)",
                (entity_id,),
            )
            conn.execute(
                "DELETE FROM statistics_short_term WHERE metadata_id IN "
                "(SELECT id FROM statistics_meta WHERE statistic_id = %s)",
                (entity_id,),
            )
            conn.execute("DELETE FROM statistics_meta WHERE statistic_id = %s", (entity_id,))
            conn.execute(
                "DELETE FROM states WHERE metadata_id IN "
                "(SELECT metadata_id FROM states_meta WHERE entity_id = %s)",
                (entity_id,),
            )
            conn.execute("DELETE FROM states_meta WHERE entity_id = %s", (entity_id,))
            conn.execute("DELETE FROM state_corrections WHERE entity_id = %s", (entity_id,))
            conn.close()


class TestSchemaOfTheLoginRole:
    def test_a_schema_named_like_the_login_does_not_hide_the_recorders_columns(
        self, config: DatabaseConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With an empty schema first on the search path, current_schema() is that schema
        # while the recorder's tables are found in public: counters were read as unknown.
        schema = f"hr_empty_{_RUN_TAG}"
        conn = _raw_connection(config)
        try:
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')  # nosec B608
            adapter = PostgresAdapter(config)
            real = adapter._connect

            def connect() -> Any:
                connection = real()
                connection.execute(f'SET search_path TO "{schema}", public')  # nosec B608
                connection.commit()
                return connection

            monkeypatch.setattr(adapter, "_connect", connect)
            assert "has_sum" in adapter._statistics_meta_columns()
            assert "sum" in adapter._statistics_columns("statistics")
        finally:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}"')  # nosec B608
            conn.close()


def _add_removal_row(config: DatabaseConfig, entity_id: str, ts: float) -> None:
    """The empty row Home Assistant writes when an entity is removed."""
    conn = _raw_connection(config)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT metadata_id FROM states_meta WHERE entity_id = %s", (entity_id,))
            metadata_id = cur.fetchone()["metadata_id"]
            cur.execute(
                "INSERT INTO states (metadata_id, state, last_updated_ts, last_reported_ts) "
                "VALUES (%s, '', %s, %s)",
                (metadata_id, ts, ts),
            )
        conn.commit()
    finally:
        conn.close()


class TestRemovedEntity:
    """An entity whose history ends with Home Assistant's removal row."""

    BASE = time.time() - 86400

    @pytest.fixture
    def removed_entity(self, config: DatabaseConfig, request: Any) -> Iterator[str]:
        entity_id = f"sensor.removed_it_{request.node.name.lower()[:40]}"
        _create_bulk_test_entity(
            config, entity_id, [(self.BASE, "10.0"), (self.BASE + 300, "21.5")]
        )
        _add_removal_row(config, entity_id, self.BASE + 600)
        try:
            yield entity_id
        finally:
            _delete_bulk_test_entity(config, entity_id)

    def test_the_last_reading_is_shown_and_the_removal_is_flagged(
        self, db: PostgresAdapter, removed_entity: str
    ) -> None:
        [listed] = db.list_entities(search=removed_entity)
        assert (listed.last_value, listed.removed) == ("21.5", True)
        # The time is when it was removed, not when the last reading came in.
        assert listed.last_updated_ts == pytest.approx(self.BASE + 600)

    def test_the_entity_page_reads_the_same(self, db: PostgresAdapter, removed_entity: str) -> None:
        entity = db.get_entity(removed_entity)
        assert (entity.last_value, entity.removed) == ("21.5", True)
        assert entity.last_updated_ts == pytest.approx(self.BASE + 600)

    def test_an_entity_still_reporting_is_not_flagged(self, db: PostgresAdapter) -> None:
        entity = db.get_entity(TEMPERATURE)
        assert entity.removed is False
        assert entity.last_value not in (None, "")


class TestBulkCorrectionIntegration:
    # 1_780_002_000.0 is exactly on an hour boundary; +600 keeps every reading
    # in this fixture (spanning up to 1200s further) inside that same hour.
    BASE = 1_780_002_600.0

    @pytest.fixture
    def bulk_entity(self, config: DatabaseConfig, request: Any) -> Iterator[str]:
        entity_id = f"sensor.bulk_it_{request.node.name.lower()[:40]}"
        readings = [
            (self.BASE, "10.0"),
            (self.BASE + 300, "-999.0"),
            (self.BASE + 600, "-999.0"),
            (self.BASE + 900, "-999.0"),
            (self.BASE + 1200, "30.0"),
        ]
        _create_bulk_test_entity(config, entity_id, readings)
        try:
            yield entity_id
        finally:
            _delete_bulk_test_entity(config, entity_id)

    def _range(self, db: PostgresAdapter, entity_id: str) -> tuple[float, float]:
        points = db.fetch_states(entity_id, 0, 2_000_000_000, limit=5000).points
        return points[100].ts, points[110].ts

    @pytest.mark.parametrize("nearest", ["nan", "inf", "-inf"])
    def test_interpolation_refuses_an_anchor_that_is_not_a_finite_number(
        self, db: PostgresAdapter, config: Any, nearest: str
    ) -> None:
        # The nearest reading after the range is not a usable number. Interpolating
        # from it wrote 'nan' or 'inf' into the history, so there is no anchor at all.
        entity_id = "sensor.bulk_it_bad_anchor"
        base = 1_780_002_600.0
        readings = [
            (base, "10.0"),
            (base + 300, "-999.0"),
            (base + 600, "-999.0"),
            (base + 900, nearest),
            (base + 1200, "30.0"),
        ]
        _create_bulk_test_entity(config, entity_id, readings)
        try:
            with pytest.raises(InvalidRange, match="Cannot interpolate"):
                db.apply_bulk_correction(
                    entity_id=entity_id,
                    start_ts=base + 300,
                    end_ts=base + 900,
                    strategy="interpolate",
                    value=None,
                    quality=Quality.FROZEN,
                    note=None,
                    created_by="pytest",
                )
            assert not db.bulk_correction_preview(entity_id, base + 300, base + 900).can_interpolate
            values = [p.value for p in db.fetch_states(entity_id, base + 300, base + 900).points]
            assert values == ["-999.0", "-999.0"]
        finally:
            _delete_bulk_test_entity(config, entity_id)

    def test_constant_strategy_writes_every_row_through_real_sql(self, db: PostgresAdapter) -> None:
        start, end = self._range(db, TEMPERATURE)
        result = db.apply_bulk_correction(
            entity_id=TEMPERATURE,
            start_ts=start,
            end_ts=end,
            strategy="constant",
            value="20.0",
            quality=Quality.FROZEN,
            note=None,
            created_by="pytest",
        )
        assert result.applied == 10
        assert result.skipped == 0
        values = {p.value for p in db.fetch_states(TEMPERATURE, start, end).points}
        assert values == {"20.0"}

    def test_a_reading_changed_while_the_bulk_waited_is_refused_not_corrected_twice(
        self, db: PostgresAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Another correction committed between reading the rows and locking them.
        start, end = self._range(db, TEMPERATURE)
        real = db._bulk_target_rows

        def stale(cur: Any, entity_id: str, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
            rows = real(cur, entity_id, start_ts, end_ts)
            rows[1]["state"] = "not what it holds now"
            return rows

        monkeypatch.setattr(db, "_bulk_target_rows", stale)
        before = [p.value for p in db.fetch_states(TEMPERATURE, start, end).points]
        with pytest.raises(ConcurrentModification):
            db.apply_bulk_correction(
                entity_id=TEMPERATURE,
                start_ts=start,
                end_ts=end,
                strategy="constant",
                value="20.0",
                quality=Quality.FROZEN,
                note=None,
                created_by="pytest",
            )
        after = [p.value for p in db.fetch_states(TEMPERATURE, start, end).points]
        assert after == before
        assert db.list_corrections(entity_id=TEMPERATURE) == []

    def test_restoring_a_lone_correction_looks_the_entity_up_once(
        self, db: PostgresAdapter, bulk_entity: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A correction on its own in its hour also puts back the statistics it recorded,
        # which used to look the entity up again.
        result = db.apply_bulk_correction(
            entity_id=bulk_entity,
            start_ts=self.BASE + 250,
            end_ts=self.BASE + 350,
            strategy="constant",
            value="20.0",
            quality=Quality.BAD_COMM,
            note=None,
            created_by="pytest",
        )
        assert result.applied == 1
        calls: list[str] = []
        real = db.get_statistics_metadata

        def counting(entity_id: str) -> Any:
            calls.append(entity_id)
            return real(entity_id)

        monkeypatch.setattr(db, "get_statistics_metadata", counting)
        outcome = db.restore_corrections(result.correction_ids, "pytest")
        assert outcome.restored == 1
        assert calls == [bulk_entity]

    def test_restoring_many_corrections_looks_the_entity_up_once(
        self, db: PostgresAdapter, bulk_entity: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = db.apply_bulk_correction(
            entity_id=bulk_entity,
            start_ts=self.BASE + 150,
            end_ts=self.BASE + 1050,
            strategy="constant",
            value="20.0",
            quality=Quality.BAD_COMM,
            note=None,
            created_by="pytest",
        )
        calls: list[str] = []
        real = db.get_statistics_metadata

        def counting(entity_id: str) -> Any:
            calls.append(entity_id)
            return real(entity_id)

        monkeypatch.setattr(db, "get_statistics_metadata", counting)
        outcome = db.restore_corrections(result.correction_ids, "pytest")
        assert outcome.restored == 3
        assert calls == [bulk_entity]

    def test_interpolate_strategy_ramps_linearly(self, db: PostgresAdapter) -> None:
        start, end = self._range(db, TEMPERATURE)
        db.apply_bulk_correction(
            entity_id=TEMPERATURE,
            start_ts=start,
            end_ts=end,
            strategy="interpolate",
            value=None,
            quality=Quality.BAD_COMM,
            note=None,
            created_by="pytest",
        )
        values = [p.numeric_value for p in db.fetch_states(TEMPERATURE, start, end).points]
        assert all(v is not None for v in values)
        assert values == sorted(values) or values == sorted(values, reverse=True)

    def test_every_row_gets_its_own_audit_record(self, db: PostgresAdapter) -> None:
        start, end = self._range(db, TEMPERATURE)
        result = db.apply_bulk_correction(
            entity_id=TEMPERATURE,
            start_ts=start,
            end_ts=end,
            strategy="constant",
            value="20.0",
            quality=Quality.FROZEN,
            note=None,
            created_by="pytest",
        )
        assert len(set(result.correction_ids)) == result.applied
        for correction_id in result.correction_ids:
            assert db.get_correction(correction_id).corrected_value == "20.0"

    def test_two_identical_bulk_corrections_at_once_correct_each_row_once(
        self, db: PostgresAdapter
    ) -> None:
        # Both see the same rows as correctable; the second must find them already
        # corrected once the first has committed, not write a second audit row each.
        start, end = self._range(db, TEMPERATURE)
        barrier = threading.Barrier(3)
        results: list[Any] = []

        def run() -> None:
            barrier.wait()
            try:
                results.append(
                    db.apply_bulk_correction(
                        entity_id=TEMPERATURE,
                        start_ts=start,
                        end_ts=end,
                        strategy="constant",
                        value="20.0",
                        quality=Quality.FROZEN,
                        note=None,
                        created_by="pytest",
                    )
                )
            except Exception as err:  # noqa: BLE001 - reported below
                results.append(err)

        threads = [threading.Thread(target=run) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert all(not isinstance(r, Exception) for r in results), results
        applied = sum(r.applied for r in results)
        assert applied == 10
        active = [c for c in db.list_corrections(entity_id=TEMPERATURE) if c.restored_at is None]
        assert len({c.state_id for c in active}) == len(active) == 10

    def test_already_corrected_rows_are_skipped_not_failed(self, db: PostgresAdapter) -> None:
        start, end = self._range(db, TEMPERATURE)
        first = db.apply_bulk_correction(
            entity_id=TEMPERATURE,
            start_ts=start,
            end_ts=end,
            strategy="constant",
            value="20.0",
            quality=Quality.FROZEN,
            note=None,
            created_by="pytest",
        )
        second = db.apply_bulk_correction(
            entity_id=TEMPERATURE,
            start_ts=start,
            end_ts=end,
            strategy="constant",
            value="21.0",
            quality=Quality.FROZEN,
            note=None,
            created_by="pytest",
        )
        assert second.applied == 0
        assert second.skipped == first.applied

    def test_a_row_cap_violation_leaves_the_database_untouched(self, db: PostgresAdapter) -> None:
        before = len(db.list_corrections())
        with pytest.raises(InvalidRange):
            db.apply_bulk_correction(
                entity_id=TEMPERATURE,
                start_ts=0,
                end_ts=2_000_000_000,
                strategy="constant",
                value="20.0",
                quality=Quality.FROZEN,
                note=None,
                created_by="pytest",
            )
        assert len(db.list_corrections()) == before

    def test_interpolating_without_both_anchors_is_an_invalid_range(
        self, db: PostgresAdapter
    ) -> None:
        # A range starting at (or before) the very first reading has no
        # "before" anchor for the real SQL to find.
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5000).points
        start, end = points[0].ts, points[10].ts
        with pytest.raises(InvalidRange, match="numeric reading on both"):
            db.apply_bulk_correction(
                entity_id=TEMPERATURE,
                start_ts=start,
                end_ts=end,
                strategy="interpolate",
                value=None,
                quality=Quality.BAD_COMM,
                note=None,
                created_by="pytest",
            )
        assert db.list_corrections(entity_id=TEMPERATURE) == []

    def test_a_missing_constant_value_is_an_invalid_range(self, db: PostgresAdapter) -> None:
        start, end = self._range(db, TEMPERATURE)
        with pytest.raises(InvalidRange, match="value is required"):
            db.apply_bulk_correction(
                entity_id=TEMPERATURE,
                start_ts=start,
                end_ts=end,
                strategy="constant",
                value=None,
                quality=Quality.BAD_COMM,
                note=None,
                created_by="pytest",
            )

    def test_a_counter_entity_bulk_corrects_and_cascades(self, db: PostgresAdapter) -> None:
        metadata = db.get_statistics_metadata(ENERGY)
        assert metadata is not None
        start, end = self._range(db, ENERGY)
        result = db.apply_bulk_correction(
            entity_id=ENERGY,
            start_ts=start,
            end_ts=end,
            strategy="interpolate",
            value=None,
            quality=Quality.BAD_COMM,
            note=None,
            created_by="pytest",
        )
        assert result.applied > 0
        # Applied chronologically inside one transaction, so the chain each
        # row's cascade inherits is the one the previous row already fixed.
        sums = [
            float(r.sum)
            for r in db.fetch_statistics(metadata.id, 0, 2_000_000_000)
            if r.sum is not None
        ]
        assert sums == sorted(sums)

    def test_a_counter_range_ends_up_the_same_as_one_reading_at_a_time(
        self, db: PostgresAdapter
    ) -> None:
        """A range rebuilds the running totals once; the result must not differ."""
        metadata = db.get_statistics_metadata(ENERGY)
        assert metadata is not None

        def totals() -> list[float]:
            with db._cursor() as cur:
                return [
                    float(number)
                    for short_term in (True, False)
                    for row in db._statistics_with(
                        cur, metadata.id, 0, 2_000_000_000, short_term=short_term
                    )
                    for number in (row.start_ts, row.state or 0.0, row.sum or 0.0)
                ]

        points = db.fetch_states(ENERGY, 0, 2_000_000_000, limit=5000).points[100:130]
        untouched = totals()

        result = db.apply_bulk_correction(
            entity_id=ENERGY,
            start_ts=points[0].ts,
            end_ts=points[-1].ts + 0.5,
            strategy="interpolate",
            value=None,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        assert result.applied == len(points)
        as_a_range = totals()
        written = {
            p.state_id: p.value
            for p in db.fetch_states(ENERGY, points[0].ts, points[-1].ts + 0.5).points
        }
        for correction_id in result.correction_ids:
            db.restore_correction(correction_id, "pytest")
        assert totals() == pytest.approx(untouched)

        # Restoring the lot at once rebuilds once, to the same result.
        again = db.apply_bulk_correction(
            entity_id=ENERGY,
            start_ts=points[0].ts,
            end_ts=points[-1].ts + 0.5,
            strategy="interpolate",
            value=None,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
        )
        outcome = db.restore_corrections(again.correction_ids + result.correction_ids[:1], "x")
        assert outcome.restored == len(points)
        assert len(outcome.skipped) == 1  # restored before
        assert totals() == pytest.approx(untouched)

        for point in points:
            value = written[point.state_id]
            assert value is not None
            db.apply_correction(
                entity_id=ENERGY,
                state_id=point.state_id,
                expected_original=point.value,
                new_value=value,
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
                recompute_statistics=True,
            )

        assert as_a_range != pytest.approx(untouched)
        assert totals() == pytest.approx(as_a_range)


class TestHourlyExtremes:
    def test_reads_every_statistic_grouped_and_in_time_order(self, db: PostgresAdapter) -> None:
        rows = db.fetch_hourly_extremes(0.0)
        keys = [(r.entity_id, r.start_ts) for r in rows]
        assert keys and keys == sorted(keys)
        temperature = [r for r in rows if r.entity_id == TEMPERATURE]
        assert min(r.min for r in temperature if r.min is not None) == -2000.0
        assert all(r.sum is not None for r in rows if r.entity_id == ENERGY)

    def test_a_later_start_returns_nothing(self, db: PostgresAdapter) -> None:
        assert db.fetch_hourly_extremes(4_000_000_000.0) == []


class TestRestoringAMeasurement:
    """Restoring must leave the statistics matching the states."""

    @staticmethod
    def _fix(db: PostgresAdapter, point: Any) -> Any:
        return hr_corrections.apply(
            db,
            entity_id=TEMPERATURE,
            state_id=point.state_id,
            expected_original=point.value,
            new_value="99.0",
            quality="spike",
            note=None,
            created_by="pytest",
        )

    @staticmethod
    def _statistics(db: PostgresAdapter, ts: float) -> list[float]:
        metadata = db.get_statistics_metadata(TEMPERATURE)
        assert metadata is not None
        hour = ts - ts % 3600
        with db._cursor() as cur:
            return [
                float(number)
                for short_term in (True, False)
                for row in db._statistics_with(
                    cur, metadata.id, hour, hour + 7200, short_term=short_term
                )
                for number in (row.mean or 0.0, row.min or 0.0, row.max or 0.0)
            ]

    def test_another_correction_in_the_hour_stays_in_the_statistics(
        self, db: PostgresAdapter
    ) -> None:
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5000).points
        first, second = next(
            (a, b) for a, b in itertools.pairwise(points[200:]) if a.ts // 3600 == b.ts // 3600
        )
        untouched = self._statistics(db, first.ts)
        older = self._fix(db, first)
        newer = self._fix(db, second)

        db.restore_correction(older.id, "pytest")
        assert max(self._statistics(db, first.ts)) == pytest.approx(99.0)

        db.restore_correction(newer.id, "pytest")
        assert self._statistics(db, first.ts) == pytest.approx(untouched)

    def test_the_following_bucket_is_put_back_too(self, db: PostgresAdapter) -> None:
        # The last reading of a 5-minute bucket is carried into the next one.
        points = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=5000).points
        last = next(a for a, b in itertools.pairwise(points[200:]) if a.ts // 300 != b.ts // 300)
        untouched = self._statistics(db, last.ts)

        db.restore_correction(self._fix(db, last).id, "pytest")

        assert self._statistics(db, last.ts) == pytest.approx(untouched)


class TestProblemScanCutOff:
    def test_each_sensor_is_scanned_from_its_own_oldest_reading(self, db: PostgresAdapter) -> None:
        """Another sensor reaching further back must not widen this one's scan."""
        metadata = db.get_statistics_metadata(TEMPERATURE)
        assert metadata is not None
        first = db.fetch_states(TEMPERATURE, 0, 2_000_000_000, limit=1).points[0].ts
        old_hour = (first // 3600 - 100) * 3600
        with db._transaction() as cur:
            cur.execute(
                "INSERT INTO statistics (metadata_id, start_ts, created_ts, mean, min, max) "
                "VALUES (%s, %s, %s, 1, 1, 1)",
                (metadata.id, old_hour, old_hour),
            )
            cur.execute(
                "INSERT INTO states (state, metadata_id, last_updated_ts) "
                "SELECT '1', metadata_id, %s FROM states_meta WHERE entity_id = %s",
                (old_hour - 360000, ENERGY),
            )
        try:
            rows = db.fetch_hourly_extremes(0.0, TEMPERATURE)
            assert rows and min(r.start_ts for r in rows) > first - 3600
        finally:
            with db._transaction() as cur:
                cur.execute(
                    "DELETE FROM statistics WHERE metadata_id = %s AND start_ts = %s",
                    (metadata.id, old_hour),
                )
                cur.execute("DELETE FROM states WHERE last_updated_ts = %s", (old_hour - 360000,))


class TestSensorTraits:
    def test_reads_device_class_and_unit_from_the_recorder(self, db: PostgresAdapter) -> None:
        traits = db.fetch_sensor_traits()
        assert traits[TEMPERATURE].device_class == "temperature"
        assert traits[TEMPERATURE].unit == "°C"
        assert db.fetch_sensor_traits(ENERGY).keys() == {ENERGY}


def _create_bulk_test_entity(
    config: DatabaseConfig,
    entity_id: str,
    readings: list[tuple[float, str]],
    *,
    mean_type: int = 1,
    has_sum: bool = False,
) -> None:
    """Insert a dedicated entity with exact readings, for a bulk-correction test.

    The seeded 7-day fixture is a random walk, which is wrong for asserting a
    precise interpolated value: this needs anchors and gaps whose numbers are
    chosen, not sampled. `entity_id` should be unique per test — tests in this
    class run against the same real database, and this leaves rows behind for
    _delete_bulk_test_entity to clean up rather than trying to reuse them.

    Statistics rows are built from hr_statistics — the same functions the
    application uses, verified against a live recorder — rather than a fresh
    approximation. A fixture that computes statistics its own way has already
    hidden three real bugs in this project; see ARCHITECTURE.md.
    """
    from hr_statistics import (
        HOURLY_SECONDS,
        SHORT_TERM_SECONDS,
        CounterBucket,
        Reading,
        bucket_start,
        cascade_sums,
        recompute_short_term,
        summarise_hourly,
    )

    numeric = [(ts, float(value)) for ts, value in readings]
    starts = sorted({bucket_start(ts, SHORT_TERM_SECONDS) for ts, _ in numeric})

    conn = _raw_connection(config)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO states_meta (entity_id) VALUES (%s) RETURNING metadata_id",
                (entity_id,),
            )
            metadata_id = cur.fetchone()["metadata_id"]
            cur.execute(
                "INSERT INTO statistics_meta "
                "(statistic_id, source, has_sum, mean_type, unit_of_measurement) "
                "VALUES (%s, 'recorder', %s, %s, %s) RETURNING id",
                (entity_id, has_sum, mean_type, "°C"),
            )
            stats_metadata_id = cur.fetchone()["id"]
            cur.executemany(
                "INSERT INTO states (metadata_id, state, last_updated_ts, last_reported_ts) "
                "VALUES (%s, %s, %s, %s)",
                [(metadata_id, value, ts, ts) for ts, value in readings],
            )

            if has_sum:
                buckets = [
                    CounterBucket(
                        start_ts=start, state=next(v for t, v in numeric if t == start), sum=None
                    )
                    for start in starts
                ]
                chained = [CounterBucket(buckets[0].start_ts, buckets[0].state, 0.0)]
                chained.extend(cascade_sums(buckets[1:], buckets[0].state, 0.0))
                cur.executemany(
                    "INSERT INTO statistics_short_term "
                    "(created_ts, metadata_id, start_ts, state, sum) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(b.start_ts, stats_metadata_id, b.start_ts, b.state, b.sum) for b in chained],
                )
                hourly: dict[float, CounterBucket] = {}
                for bucket in chained:
                    hourly[bucket_start(bucket.start_ts, HOURLY_SECONDS)] = bucket
                cur.executemany(
                    "INSERT INTO statistics (created_ts, metadata_id, start_ts, state, sum) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(h, stats_metadata_id, h, b.state, b.sum) for h, b in sorted(hourly.items())],
                )
            else:
                short_term_buckets = []
                for start in starts:
                    inside = [
                        Reading(value=v, ts=t)
                        for t, v in numeric
                        if start <= t < start + SHORT_TERM_SECONDS
                    ]
                    carried = [Reading(value=v, ts=t) for t, v in numeric if t < start]
                    selected = (carried[-1:] if carried else []) + inside
                    short_term_buckets.append(recompute_short_term(selected, start))
                cur.executemany(
                    "INSERT INTO statistics_short_term "
                    "(created_ts, metadata_id, start_ts, mean, min, max) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (b.start_ts, stats_metadata_id, b.start_ts, b.mean, b.min, b.max)
                        for b in short_term_buckets
                    ],
                )
                by_hour: dict[float, list[Any]] = {}
                for bucket in short_term_buckets:
                    by_hour.setdefault(bucket_start(bucket.start_ts, HOURLY_SECONDS), []).append(
                        bucket
                    )
                hourly_summaries = [
                    summarise_hourly(buckets_in_hour, hour_start)
                    for hour_start, buckets_in_hour in sorted(by_hour.items())
                ]
                cur.executemany(
                    "INSERT INTO statistics (created_ts, metadata_id, start_ts, mean, min, max) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (b.start_ts, stats_metadata_id, b.start_ts, b.mean, b.min, b.max)
                        for b in hourly_summaries
                    ],
                )
        conn.commit()
    finally:
        conn.close()


def _delete_bulk_test_entity(config: DatabaseConfig, entity_id: str) -> None:
    conn = _raw_connection(config)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT metadata_id FROM states_meta WHERE entity_id = %s", (entity_id,))
            row = cur.fetchone()
            if row:
                metadata_id = row["metadata_id"]
                cur.execute("DELETE FROM states WHERE metadata_id = %s", (metadata_id,))
                cur.execute("DELETE FROM states_meta WHERE metadata_id = %s", (metadata_id,))
            cur.execute("SELECT id FROM statistics_meta WHERE statistic_id = %s", (entity_id,))
            row = cur.fetchone()
            if row:
                stats_id = row["id"]
                cur.execute("DELETE FROM statistics WHERE metadata_id = %s", (stats_id,))
                cur.execute("DELETE FROM statistics_short_term WHERE metadata_id = %s", (stats_id,))
                cur.execute("DELETE FROM statistics_meta WHERE id = %s", (stats_id,))
            cur.execute("DELETE FROM state_corrections WHERE entity_id = %s", (entity_id,))
        conn.commit()
    finally:
        conn.close()


class TestCounterTotalsStayTrue:
    """A correction must not move totals by anything but what it corrects."""

    HOUR = 1_780_002_000.0

    def _correct(self, db: PostgresAdapter, entity_id: str, ts: float, new_value: str) -> None:
        points = db.fetch_states(entity_id, 0, self.HOUR + 86400).points
        target = next(p for p in points if p.ts == ts)
        assert target.state_id is not None and target.value is not None
        db.apply_correction(
            entity_id=entity_id,
            state_id=target.state_id,
            expected_original=target.value,
            new_value=new_value,
            quality=Quality.SPIKE,
            note=None,
            created_by="pytest",
            recompute_statistics=True,
        )

    def _totals(self, db: PostgresAdapter, entity_id: str) -> list[float]:
        meta = db.get_statistics_metadata(entity_id)
        assert meta is not None
        rows = db.fetch_statistics(meta.id, 0, 2_000_000_000)
        return [float(r.sum) for r in rows]  # type: ignore[arg-type]

    def test_a_gap_before_the_correction_keeps_the_earlier_total(
        self, db: PostgresAdapter, config: Any
    ) -> None:
        entity_id = "sensor.bulk_it_total_after_gap"
        later = self.HOUR + 3 * 3600
        readings = [
            (self.HOUR, "100.0"),
            (self.HOUR + 300, "150.0"),
            (later, "160.0"),
            (later + 300, "170.0"),
        ]
        _create_bulk_test_entity(config, entity_id, readings, has_sum=True)
        try:
            self._correct(db, entity_id, later, "165.0")
            assert self._totals(db, entity_id) == pytest.approx([50.0, 70.0])
        finally:
            _delete_bulk_test_entity(config, entity_id)

    def test_a_correction_older_than_the_five_minute_history(
        self, db: PostgresAdapter, config: Any
    ) -> None:
        entity_id = "sensor.bulk_it_total_after_purge"
        readings = [
            (self.HOUR, "100.0"),
            (self.HOUR + 3600, "150.0"),
            (self.HOUR + 7200, "160.0"),
            (self.HOUR + 10800, "170.0"),
        ]
        _create_bulk_test_entity(config, entity_id, readings, has_sum=True)
        _purge_short_term(config, entity_id, self.HOUR + 7200)
        try:
            self._correct(db, entity_id, self.HOUR + 3600, "155.0")
            assert self._totals(db, entity_id) == pytest.approx([0.0, 55.0, 60.0, 70.0])
        finally:
            _delete_bulk_test_entity(config, entity_id)

    def test_a_reading_in_another_unit_is_converted(self, db: PostgresAdapter, config: Any) -> None:
        entity_id = "sensor.bulk_it_total_mixed_units"
        # Statistics kept in Wh, as compiled; the later readings were reported in kWh.
        readings = [(self.HOUR, "3000"), (self.HOUR + 300, "3200"), (self.HOUR + 600, "3400")]
        _create_bulk_test_entity(config, entity_id, readings, has_sum=True)
        kwh = {self.HOUR + 300: "kWh", self.HOUR + 600: "kWh"}
        values = {self.HOUR + 300: "3.2", self.HOUR + 600: "3.4"}
        _set_units(config, entity_id, "Wh", kwh, values)
        try:
            self._correct(db, entity_id, self.HOUR + 300, "3.1")
            assert self._totals(db, entity_id)[-1] == pytest.approx(400.0)
        finally:
            _delete_bulk_test_entity(config, entity_id)

    def test_an_unknown_unit_changes_nothing(self, db: PostgresAdapter, config: Any) -> None:
        entity_id = "sensor.bulk_it_total_odd_unit"
        readings = [(self.HOUR, "100.0"), (self.HOUR + 300, "110.0")]
        _create_bulk_test_entity(config, entity_id, readings, has_sum=True)
        _set_units(config, entity_id, "Wh", {self.HOUR + 300: "bananas"})
        try:
            before = self._totals(db, entity_id)
            with pytest.raises(InvalidRange):
                self._correct(db, entity_id, self.HOUR + 300, "105.0")
            points = db.fetch_states(entity_id, 0, self.HOUR + 86400).points
            assert [p.value for p in points] == ["100.0", "110.0"]
            assert self._totals(db, entity_id) == before
        finally:
            _delete_bulk_test_entity(config, entity_id)


@contextlib.contextmanager
def _cursor(config: Any) -> Iterator[Any]:
    with _raw_connection(config) as conn, conn.cursor() as cur:
        yield cur


def _set_units(
    config: Any,
    entity_id: str,
    statistics: str,
    states: dict[float, str],
    values: dict[float, str] | None = None,
) -> None:
    """Give the statistics a unit, and chosen readings their own."""
    with _cursor(config) as cur:
        cur.execute(
            "UPDATE statistics_meta SET unit_of_measurement = %s WHERE statistic_id = %s",
            (statistics, entity_id),
        )
        for ts, unit in states.items():
            cur.execute(
                "INSERT INTO state_attributes (hash, shared_attrs) VALUES (%s, %s)",
                (0, f'{{"unit_of_measurement": "{unit}"}}'),
            )
            cur.execute("SELECT MAX(attributes_id) AS id FROM state_attributes")
            row = cur.fetchone()
            cur.execute(
                "UPDATE states SET attributes_id = %s WHERE last_updated_ts = %s AND "
                "metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id = %s)",
                (row["id"], ts, entity_id),
            )
        for ts, value in (values or {}).items():
            cur.execute(
                "UPDATE states SET state = %s WHERE last_updated_ts = %s AND metadata_id = "
                "(SELECT metadata_id FROM states_meta WHERE entity_id = %s)",
                (value, ts, entity_id),
            )


def _purge_short_term(config: Any, entity_id: str, before_ts: float) -> None:
    """Drop old 5-minute rows, as Home Assistant's retention does."""
    with _cursor(config) as cur:
        cur.execute(
            "DELETE FROM statistics_short_term WHERE start_ts < %s AND metadata_id = "
            "(SELECT id FROM statistics_meta WHERE statistic_id = %s)",
            (before_ts, entity_id),
        )


class TestSensorSource:
    def test_the_source_attribute_names_the_sensor_read_from(
        self, db: PostgresAdapter, config: Any
    ) -> None:
        entity_id = "sensor.bulk_it_integral"
        _create_bulk_test_entity(config, entity_id, [(1_780_002_000.0, "1")], has_sum=True)
        try:
            with _cursor(config) as cur:
                cur.execute(
                    "INSERT INTO state_attributes (hash, shared_attrs) VALUES (%s, %s)",
                    (0, '{"source": "sensor.power"}'),
                )
                cur.execute("SELECT MAX(attributes_id) AS id FROM state_attributes")
                row = cur.fetchone()
                cur.execute(
                    "UPDATE states SET attributes_id = %s WHERE metadata_id = "
                    "(SELECT metadata_id FROM states_meta WHERE entity_id = %s)",
                    (row["id"], entity_id),
                )
            assert db.fetch_sensor_traits(entity_id)[entity_id].source == "sensor.power"
        finally:
            _delete_bulk_test_entity(config, entity_id)


class TestCorrectionKeepsAdjustments:
    HOUR = 1_780_002_000.0

    def test_an_adjusted_total_survives_an_earlier_correction_and_its_restore(
        self, db: PostgresAdapter, config: Any
    ) -> None:
        entity_id = "sensor.bulk_it_adjusted_total"
        readings = [(self.HOUR + 300 * i, str(100.0 + 10 * i)) for i in range(6)]
        _create_bulk_test_entity(config, entity_id, readings, has_sum=True)
        try:
            meta = db.get_statistics_metadata(entity_id)
            assert meta is not None
            # As Home Assistant's "adjust sum" leaves it: totals moved, readings not.
            with _cursor(config) as cur:
                for table in ("statistics_short_term", "statistics"):
                    cur.execute(
                        f"UPDATE {table} SET sum = sum + 1000 "
                        "WHERE metadata_id = %s AND start_ts >= %s",
                        (meta.id, self.HOUR + 1200 if table != "statistics" else self.HOUR),
                    )

            def totals() -> list[float]:
                rows = db.fetch_statistics(meta.id, 0, 2_000_000_000, short_term=True)
                return [float(r.sum) for r in rows]  # type: ignore[arg-type]

            before = totals()
            points = db.fetch_states(entity_id, 0, self.HOUR + 86400).points
            target = next(p for p in points if p.ts == self.HOUR + 300)
            assert target.state_id is not None
            correction = db.apply_correction(
                entity_id=entity_id,
                state_id=target.state_id,
                expected_original="110.0",
                new_value="105.0",
                quality=Quality.SPIKE,
                note=None,
                created_by="pytest",
                recompute_statistics=True,
            )
            assert totals() == pytest.approx([0.0, 5.0, 20.0, 30.0, 1040.0, 1050.0])

            db.restore_correction(correction.id, "pytest")
            assert totals() == pytest.approx(before)
        finally:
            _delete_bulk_test_entity(config, entity_id)


class _SparseRig(Rig):
    """The shared sparse-sensor scenarios, run against this server."""

    def __init__(self, config: DatabaseConfig, adapter: PostgresAdapter) -> None:
        super().__init__(f"sensor.sparse_{_RUN_TAG}_{next(_SPARSE_COUNTER)}")
        self._conn = _raw_connection(config)
        self._adapter = adapter

    def run(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._conn.execute(sql.replace("?", "%s"), params)

    def fetch(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        cur = self._conn.execute(sql.replace("?", "%s"), params)
        return [tuple(row.values()) for row in cur.fetchall()]

    def many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        with self._conn.cursor() as cur:
            cur.executemany(sql.replace("?", "%s"), rows)

    def adapter(self) -> PostgresAdapter:
        return self._adapter

    def close(self) -> None:
        self._conn.close()


_SPARSE_COUNTER = itertools.count()


class TestSparseSensors:
    """Sensors that report seldom, or several times to a bucket (see sparse_scenarios)."""

    @pytest.fixture
    def rig(self, config: DatabaseConfig, db: PostgresAdapter) -> Iterator[_SparseRig]:
        rig = _SparseRig(config, db)
        try:
            yield rig
        finally:
            try:
                rig.cleanup()
            finally:
                rig.close()

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__.removeprefix("check_"))
    def test_the_statistics_match_what_home_assistant_would_have_stored(
        self, rig: _SparseRig, scenario: Any
    ) -> None:
        scenario(rig)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_random_sensors_and_corrections_match_a_rebuild(
        self, rig: _SparseRig, seed: int
    ) -> None:
        run_case(rig, seed)
