"""MariaDB/MySQL implementation of DatabaseAdapter.

Every SQL string in the project lives in this module. The queries target
recorder schema 28 and above, where states.entity_id has been replaced by a
metadata_id foreign key into states_meta.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pymysql
from pymysql.constants import CLIENT
from pymysql.cursors import DictCursor

from hr_config import DatabaseConfig
from hr_db import (
    MAX_BULK_ROWS,
    MIN_SCHEMA_VERSION,
    ConcurrentModification,
    ConnectionFailed,
    DatabaseAdapter,
    InvalidRange,
    LockTimeout,
    NotFound,
)
from hr_models import (
    BulkCorrectionResult,
    BulkPreview,
    BulkRestoreResult,
    Correction,
    Entity,
    HealthReport,
    HourlyExtreme,
    Quality,
    SensorTraits,
    SensorType,
    StatePoint,
    StateSeries,
    StatisticsMetadata,
    StatisticsRow,
)
from hr_sql_utils import (
    device_class_of,
    effective_sensor_type,
    escape_like,
    is_removed,
    is_total_increasing,
    require_numeric_state,
    source_of,
    statistics_value,
    to_float,
    window_steps,
)
from hr_statistics import (
    HOURLY_SECONDS,
    SHORT_TERM_SECONDS,
    CounterBucket,
    MeasurementBucket,
    Reading,
    affected_by,
    amend_partial_hour,
    bucket_start,
    recompute_short_term,
    shift_totals,
    summarise_hourly,
)

_LOGGER = logging.getLogger(__name__)

# MySQL error codes translated into domain errors.
_ER_LOCK_WAIT_TIMEOUT = 1205
_ER_LOCK_DEADLOCK = 1213
_ER_NO_SUCH_TABLE = 1146
# Another transaction changed the row since this one's snapshot (the recorder writes
# the same table). Nothing was written; reading again and retrying is the remedy.
_ER_CHECKREAD = 1020
# The connection to the server was lost mid-request.
_ER_CONNECTION_LOST = (2003, 2006, 2013)

AUDIT_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS state_corrections (
  id                    BIGINT AUTO_INCREMENT PRIMARY KEY,
  entity_id             VARCHAR(255) NOT NULL,
  sensor_type           ENUM('measurement','counter','unknown')
                            NOT NULL DEFAULT 'unknown',

  -- Primary key of the corrected states row. Corrections are targeted by this
  -- rather than by a timestamp comparison: last_updated_ts is a float epoch.
  state_id              BIGINT DEFAULT NULL,
  state_ts              DOUBLE NOT NULL,
  state_dt              DATETIME DEFAULT NULL,

  -- Originals captured before the change. This phase fills only the states
  -- column; the statistics columns are reserved for the phase that corrects
  -- statistics_short_term and statistics.
  orig_state_value      VARCHAR(255),
  orig_sst_mean         DOUBLE,
  orig_sst_min          DOUBLE,
  orig_sst_max          DOUBLE,
  orig_sst_state        DOUBLE,
  orig_sst_sum          DOUBLE,
  orig_stat_mean        DOUBLE,
  orig_stat_min         DOUBLE,
  orig_stat_max         DOUBLE,
  orig_stat_state       DOUBLE,
  orig_stat_sum         DOUBLE,

  corrected_value       VARCHAR(255) NOT NULL,

  sum_delta_applied     DOUBLE DEFAULT NULL,
  cascade_rows_updated  INT DEFAULT NULL,

  -- This phase corrects states only, so the flag stays 0 and a later phase
  -- can find every correction whose statistics still need recomputing.
  stats_corrected       TINYINT(1) NOT NULL DEFAULT 0,

  quality               ENUM('bad_comm','out_of_range','spike','frozen',
                             'uncertain') NOT NULL DEFAULT 'uncertain',
  note                  VARCHAR(255) DEFAULT NULL,
  created_at            DATETIME DEFAULT CURRENT_TIMESTAMP,
  created_by            VARCHAR(255) NOT NULL DEFAULT 'user',
  restored_at           DATETIME DEFAULT NULL,
  restored_by           VARCHAR(255) DEFAULT NULL,

  -- Set when a user dismisses an orphaned correction (9.11) rather than
  -- re-applying it. Added after the table's first release, so
  -- ensure_audit_table also ALTERs any table created before this existed.
  dismissed_at          DATETIME DEFAULT NULL,
  dismissed_by          VARCHAR(255) DEFAULT NULL,

  KEY idx_entity_ts (entity_id, state_ts),
  KEY idx_state_id (state_id),
  KEY idx_active (entity_id, restored_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

# Columns added after the table's first release. ensure_audit_table ALTERs
# them in for a table that predates this list, so upgrading never loses the
# audit trail already on disk.
_AUDIT_TABLE_MIGRATIONS = (
    "ALTER TABLE state_corrections ADD COLUMN IF NOT EXISTS "
    + "dismissed_at DATETIME DEFAULT NULL",
    "ALTER TABLE state_corrections ADD COLUMN IF NOT EXISTS "
    + "dismissed_by VARCHAR(255) DEFAULT NULL",
)

_CORRECTION_COLUMNS = """
    id, entity_id, sensor_type, state_id, state_ts, orig_state_value,
    corrected_value, quality, note, created_at, created_by,
    restored_at, restored_by, stats_corrected, dismissed_at, dismissed_by
"""

# Same columns, qualified for the join in find_orphaned_corrections.
_CORRECTION_COLUMNS_QUALIFIED = """
    c.id, c.entity_id, c.sensor_type, c.state_id, c.state_ts, c.orig_state_value,
    c.corrected_value, c.quality, c.note, c.created_at, c.created_by,
    c.restored_at, c.restored_by, c.stats_corrected, c.dismissed_at, c.dismissed_by
"""


WRITE_BATCH_ROWS = 1000


class MariaDBAdapter(DatabaseAdapter):
    """Talks to the recorder database over TCP, one connection per operation."""

    def __init__(self, config: DatabaseConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        # statistics_meta gained mean_type in schema 48 and has_mean is
        # deprecated from HA 2026.11, so the sensor-type expression is built
        # from whichever columns this database actually has.
        self._stats_meta_columns: set[str] | None = None
        self._statistics_columns_cache: dict[str, set[str]] = {}

    # -- connection --------------------------------------------------------

    def _connect(self) -> pymysql.connections.Connection:
        try:
            return pymysql.connect(
                host=self._config.host,
                port=self._config.port,
                user=self._config.user,
                password=self._config.password,
                database=self._config.name,
                cursorclass=DictCursor,
                autocommit=False,
                charset="utf8mb4",
                connect_timeout=10,
                read_timeout=60,
                write_timeout=60,
                # Without this, MySQL's protocol reports rows *changed* by an
                # UPDATE, not rows *matched* — 0 whenever a correction's new
                # value happens to equal the row's current one. Every
                # `cur.rowcount != 1` check in this adapter (guarding against
                # a row disappearing mid-transaction) would then misfire on
                # that same, otherwise ordinary, no-op correction.
                client_flag=CLIENT.FOUND_ROWS,
                init_command=(
                    f"SET SESSION innodb_lock_wait_timeout = {self._config.lock_wait_timeout}"
                ),
            )
        except pymysql.Error as err:
            raise ConnectionFailed(str(err)) from err

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        """A read-only cursor on a short-lived connection."""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                yield cur
        except pymysql.err.OperationalError as err:
            translated = self._translate(err)
            if translated is None:
                raise
            raise translated from err
        except pymysql.err.InterfaceError as err:
            raise ConnectionFailed(str(err)) from err
        finally:
            self._close(conn)

    @staticmethod
    def _close(conn: Any) -> None:
        """Close a connection that may already be gone, without hiding the real error."""
        with suppress(pymysql.err.Error):
            conn.close()

    @staticmethod
    def _translate(err: pymysql.err.OperationalError) -> Exception | None:
        """The domain error for a server error that is not a fault in this code."""
        code = err.args[0] if err.args else None
        if code in (_ER_LOCK_WAIT_TIMEOUT, _ER_LOCK_DEADLOCK):
            return LockTimeout("The recorder is currently holding this row. Please try again.")
        if code == _ER_CHECKREAD:
            return ConcurrentModification(
                "The recorder changed this reading while it was being corrected. "
                "Reload and try again."
            )
        if code in _ER_CONNECTION_LOST:
            return ConnectionFailed(str(err))
        return None

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        """A write transaction, committed on success and rolled back on error."""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                try:
                    yield cur
                    conn.commit()
                except Exception:
                    # A dead connection takes its transaction with it (the server rolls it
                    # back); the error that got us here is the one to report, not this one.
                    with suppress(pymysql.err.Error):
                        conn.rollback()
                    raise
        except pymysql.err.OperationalError as err:
            translated = self._translate(err)
            if translated is None:
                raise
            raise translated from err
        except pymysql.err.InterfaceError as err:
            raise ConnectionFailed(str(err)) from err
        finally:
            self._close(conn)

    def close(self) -> None:
        # Connections are per-operation; nothing is held open.
        return None

    # -- startup gates -----------------------------------------------------

    def check_health(self) -> HealthReport:
        errors: list[str] = []
        warnings: list[str] = []
        schema_version: int | None = None
        server_version: str | None = None
        can_update = False
        audit_ready = False

        try:
            with self._cursor() as cur:
                cur.execute("SELECT VERSION() AS v")
                row = cur.fetchone()
                server_version = row["v"] if row else None

                schema_version = self._read_schema_version(cur)
                if schema_version is None:
                    errors.append(
                        "Could not read the recorder schema version. Is this the "
                        "Home Assistant database?"
                    )
                elif schema_version < MIN_SCHEMA_VERSION:
                    errors.append(
                        f"Recorder schema {schema_version} is too old. This add-on needs "
                        f"schema {MIN_SCHEMA_VERSION} or newer (Home Assistant 2022.4 and "
                        "later). Please update Home Assistant first."
                    )

                can_update = self._has_update_privilege(cur)
                if not can_update:
                    errors.append(
                        "The database user lacks the UPDATE privilege on "
                        f"'{self._config.name}'. Grant it in the MariaDB add-on "
                        "configuration."
                    )

                cur.execute(
                    "SELECT COUNT(*) AS n FROM information_schema.tables "
                    "WHERE table_schema = %s AND table_name = 'state_corrections'",
                    (self._config.name,),
                )
                audit_ready = bool(cur.fetchone()["n"])
        except ConnectionFailed as err:
            return HealthReport(connected=False, errors=[str(err)])

        return HealthReport(
            connected=True,
            schema_version=schema_version,
            server_version=server_version,
            can_update=can_update,
            audit_table_ready=audit_ready,
            errors=errors,
            warnings=warnings,
        )

    @staticmethod
    def _read_schema_version(cur: Any) -> int | None:
        try:
            cur.execute("SELECT MAX(schema_version) AS v FROM schema_changes")
            row = cur.fetchone()
        except pymysql.Error:
            return None
        if row and row["v"] is not None:
            return int(row["v"])
        return None

    @staticmethod
    def _has_update_privilege(cur: Any) -> bool:
        try:
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
        except pymysql.Error:
            # Cannot introspect; assume the privilege exists and let a real
            # correction fail loudly rather than block the user on a guess.
            return True
        for row in cur.fetchall():
            grant = next(iter(row.values()))
            if not isinstance(grant, str):
                continue
            head = grant.split(" ON ", 1)[0].upper()
            if "ALL PRIVILEGES" in head or re.search(r"\bUPDATE\b", head):
                return True
        return False

    def ensure_audit_table(self) -> None:
        with self._transaction() as cur:
            cur.execute(AUDIT_TABLE_DDL)
            for migration in _AUDIT_TABLE_MIGRATIONS:
                cur.execute(migration)

    # -- sensor type -------------------------------------------------------

    def _statistics_meta_columns(self) -> set[str]:
        if self._stats_meta_columns is None:
            with self._cursor() as cur:
                cur.execute(
                    "SELECT column_name AS c FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'statistics_meta'",
                    (self._config.name,),
                )
                self._stats_meta_columns = {r["c"].lower() for r in cur.fetchall()}
        return self._stats_meta_columns

    def _sensor_type_expressions(self) -> tuple[str, str]:
        """Raw (has_sum, has_mean) SQL expressions, for both SELECT and WHERE use.

        Kept separate from _sensor_type_columns's "AS has_sum" aliasing
        because a WHERE clause at the same query level cannot reference a
        SELECT-list alias — filtering by sensor type needs the raw expression
        again, not the name it is given in the SELECT list.
        """
        cols = self._statistics_meta_columns()
        has_sum = "stm.has_sum" if "has_sum" in cols else "0"

        # mean_type is authoritative wherever it exists. Home Assistant stopped
        # populating has_mean once mean_type arrived: on a current install the
        # old column is NULL for every row, so preferring it classifies every
        # measurement sensor as UNKNOWN and refuses to correct any of them.
        # has_mean is still consulted as a fallback, because rows written
        # before the migration keep their value while mean_type is NULL.
        if "mean_type" in cols and "has_mean" in cols:
            has_mean = (
                "CASE WHEN stm.mean_type IS NOT NULL THEN "
                "(CASE WHEN stm.mean_type > 0 THEN 1 ELSE 0 END) "
                "ELSE stm.has_mean END"
            )
        elif "mean_type" in cols:
            # mean_type 0 means no mean; anything above is arithmetic or circular.
            has_mean = "CASE WHEN stm.mean_type > 0 THEN 1 ELSE 0 END"
        elif "has_mean" in cols:
            has_mean = "stm.has_mean"
        else:
            has_mean = "0"
        return has_sum, has_mean

    def _sensor_type_columns(self) -> str:
        """SELECT-list fragment exposing the sensor-type inputs as has_sum/has_mean."""
        has_sum, has_mean = self._sensor_type_expressions()
        return f"{has_sum} AS has_sum, {has_mean} AS has_mean"

    def _sensor_type_where(self, sensor_type: SensorType) -> str:
        """WHERE fragment restricting to entities classified as exactly this type.

        Mirrors sensor_type_from_flags's own precedence (a sum wins over a
        mean) so filtering agrees with how every other entity_type
        classification in this adapter already works.
        """
        has_sum, has_mean = self._sensor_type_expressions()
        if sensor_type is SensorType.COUNTER:
            return f"COALESCE({has_sum}, 0) = 1"
        if sensor_type is SensorType.MEASUREMENT:
            return f"COALESCE({has_sum}, 0) = 0 AND COALESCE({has_mean}, 0) = 1"
        return f"COALESCE({has_sum}, 0) = 0 AND COALESCE({has_mean}, 0) = 0"

    @staticmethod
    def _entity_sort_expr(sort: str, sort_dir: str) -> str:
        """ORDER BY fragment for list_entities, from an allowlisted key/direction.

        Never built from the raw request values directly: sort and sort_dir
        are looked up against fixed dicts, so an unrecognised value falls back
        to the default rather than ever reaching SQL as text.
        """
        direction = "DESC" if sort_dir == "desc" else "ASC"
        if sort == "last_updated":
            # NULLS-last regardless of direction, via its own fixed-direction
            # flag column: an entity with no states at all should not jump to
            # the top of a "most recently updated" sort just because NULL
            # sorts first by default.
            return f"(latest_ts IS NULL) ASC, latest_ts {direction}, sm.entity_id ASC"
        if sort == "corrections":
            return f"correction_count {direction}, sm.entity_id ASC"
        return f"sm.entity_id {direction}"

    @staticmethod
    def sensor_type_from_flags(has_sum: Any, has_mean: Any) -> SensorType:
        """Classify a sensor from its statistics_meta flags.

        A sum takes precedence: an energy meter may carry both flags, and its
        cumulative total is what makes it a counter.
        """
        if has_sum:
            return SensorType.COUNTER
        if has_mean:
            return SensorType.MEASUREMENT
        return SensorType.UNKNOWN

    @classmethod
    def _sensor_type(cls, row: dict[str, Any]) -> SensorType:
        return cls.sensor_type_from_flags(row.get("has_sum"), row.get("has_mean"))

    # -- entity browser ----------------------------------------------------

    def _entity_filter_clause(
        self, search: str | None, sensor_type: SensorType | None
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if search:
            # Home Assistant's states_meta.entity_id is utf8mb4_bin, which makes
            # LIKE case-sensitive; both sides are lower-cased so that typing
            # "Energy" finds "sensor.energy_total", as on the other databases.
            clauses.append("LOWER(sm.entity_id) LIKE LOWER(%s) ESCAPE '\\\\'")
            params.append(f"%{escape_like(search)}%")
        if sensor_type is not None:
            clauses.append(self._sensor_type_where(sensor_type))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def count_entities(
        self, search: str | None = None, sensor_type: SensorType | None = None
    ) -> int:
        where, params = self._entity_filter_clause(search, sensor_type)
        # nosec B608 - where is built from _entity_filter_clause, whose only
        # interpolations are the fixed LIKE fragment and _sensor_type_where's
        # introspected column allowlist; the search term is bound as a
        # parameter.
        sql = f"""
            SELECT COUNT(*) AS n
            FROM states_meta sm
            LEFT JOIN statistics_meta stm ON stm.statistic_id = sm.entity_id
            {where}
        """  # nosec B608
        with self._cursor() as cur:
            cur.execute(sql, params)
            return int(cur.fetchone()["n"])

    def _list_entities_sql(self, where: str, order_by: str, correction_expr: str) -> str:
        # nosec B608 - the only interpolations are the fixed WHERE fragment
        # from _entity_filter_clause, _sensor_type_columns()'s introspected
        # column allowlist, _entity_sort_expr's own allowlisted mapping, and
        # correction_expr, which is either the fixed subquery below or the
        # literal fallback list_entities substitutes when state_corrections
        # does not exist yet; the search term is bound as a parameter.
        return f"""
            SELECT
              m.metadata_id,
              m.entity_id,
              s.state                 AS last_value,
              m.latest_ts             AS last_updated_ts,
              m.newest_state          AS newest_state,
              m.unit                  AS unit,
              m.has_sum               AS has_sum,
              m.has_mean              AS has_mean,
              m.correction_count      AS correction_count,
              JSON_UNQUOTE(JSON_EXTRACT(sa.shared_attrs, '$.friendly_name')) AS friendly_name
            FROM (
              SELECT sm.metadata_id, sm.entity_id,
                stm.unit_of_measurement AS unit,
                {self._sensor_type_columns()},
                -- The newest row that holds a value: Home Assistant ends an entity's history
                -- with an empty row when it is removed, and that is not a reading.
                (SELECT s2.state_id FROM states s2
                  WHERE s2.metadata_id = sm.metadata_id
                    AND s2.state IS NOT NULL AND s2.state <> ''
                  ORDER BY s2.last_updated_ts DESC LIMIT 1) AS last_state_id,
                (SELECT s2.last_updated_ts FROM states s2
                  WHERE s2.metadata_id = sm.metadata_id
                  ORDER BY s2.last_updated_ts DESC LIMIT 1) AS latest_ts,
                (SELECT s2.state FROM states s2
                  WHERE s2.metadata_id = sm.metadata_id
                  ORDER BY s2.last_updated_ts DESC LIMIT 1) AS newest_state,
                {correction_expr} AS correction_count
              FROM states_meta sm
              LEFT JOIN statistics_meta stm ON stm.statistic_id = sm.entity_id
              {where}
              ORDER BY {order_by}
              LIMIT %s OFFSET %s
            ) m
            LEFT JOIN states s            ON s.state_id = m.last_state_id
            LEFT JOIN state_attributes sa ON sa.attributes_id = s.attributes_id
        """  # nosec B608

    def list_entities(
        self,
        search: str | None = None,
        sensor_type: SensorType | None = None,
        sort: str = "entity_id",
        sort_dir: str = "asc",
        limit: int = 100,
        offset: int = 0,
    ) -> list[Entity]:
        where, params = self._entity_filter_clause(search, sensor_type)
        order_by = self._entity_sort_expr(sort, sort_dir)
        params.extend([limit, offset])

        # Filtering, sorting, and paging all happen inside the subquery this
        # builds, before any per-entity lookup runs — that is what keeps the
        # cost proportional to the page size rather than to the size of
        # states, which on a busy installation holds tens of millions of
        # rows. Each of latest_ts and correction_count is one correlated,
        # indexed lookup per states_meta row, so its cost scales with entity
        # count, not state count — the same shape statistics_meta already has.
        # COLLATE is required here, found the hard way against a real
        # installation: state_corrections is this add-on's own table, created
        # with whatever utf8mb4 collation the server defaulted to at CREATE
        # TABLE time (AUDIT_TABLE_DDL specifies the charset but not a
        # collation), which does not necessarily match whatever collation
        # Home Assistant's own SQLAlchemy schema gave states_meta.entity_id.
        # Comparing two columns with different implicit collations is a hard
        # MySQL/MariaDB error (1267), not a mismatch this adapter can control
        # by fixing one side's table definition — the *recorder's* collation
        # varies across Home Assistant versions and cannot be relied on to
        # match whatever this add-on's table happened to get. An explicit
        # COLLATE on either side of the comparison wins over both implicit
        # ones and resolves it regardless of what either actually is.
        correction_expr = (
            "(SELECT COUNT(*) FROM state_corrections sc "
            "WHERE sc.entity_id = sm.entity_id COLLATE utf8mb4_general_ci "
            "AND sc.restored_at IS NULL)"
        )
        sql = self._list_entities_sql(where, order_by, correction_expr)
        with self._cursor() as cur:
            try:
                cur.execute(sql, params)
                rows = cur.fetchall()
            except pymysql.Error as err:
                if not self._is_missing_audit_table(err):
                    raise
                # state_corrections is created during onboarding, so this path
                # has to work without it too — before onboarding, and whenever
                # the adapter is pointed at a database purely to look. No
                # audit table yet means no corrections yet either.
                sql = self._list_entities_sql(where, order_by, "0")
                cur.execute(sql, params)
                rows = cur.fetchall()

        return [
            self._row_to_entity(r, {r["entity_id"]: r["correction_count"] for r in rows})
            for r in rows
        ]

    def get_entity(self, entity_id: str) -> Entity:
        # nosec B608 - interpolates only _sensor_type_columns(); entity_id is
        # bound as a parameter.
        sql = f"""
            SELECT
              sm.metadata_id,
              sm.entity_id,
              s.state                 AS last_value,
              (SELECT s3.last_updated_ts FROM states s3
                WHERE s3.metadata_id = sm.metadata_id
                ORDER BY s3.last_updated_ts DESC LIMIT 1) AS last_updated_ts,
              (SELECT s3.state FROM states s3
                WHERE s3.metadata_id = sm.metadata_id
                ORDER BY s3.last_updated_ts DESC LIMIT 1) AS newest_state,
              stm.unit_of_measurement AS unit,
              {self._sensor_type_columns()},
              JSON_UNQUOTE(JSON_EXTRACT(sa.shared_attrs, '$.friendly_name')) AS friendly_name
            FROM states_meta sm
            LEFT JOIN states s ON s.state_id = (
              SELECT s2.state_id FROM states s2
               WHERE s2.metadata_id = sm.metadata_id
                 AND s2.state IS NOT NULL AND s2.state <> ''
               ORDER BY s2.last_updated_ts DESC LIMIT 1)
            LEFT JOIN state_attributes sa ON sa.attributes_id = s.attributes_id
            LEFT JOIN statistics_meta stm ON stm.statistic_id = sm.entity_id
            WHERE sm.entity_id = %s
        """  # nosec B608
        with self._cursor() as cur:
            cur.execute(sql, (entity_id,))
            row = cur.fetchone()
        if not row:
            raise NotFound(f"Unknown entity: {entity_id}")
        return self._row_to_entity(row, self._correction_counts([entity_id]))

    @classmethod
    def _row_to_entity(cls, row: dict[str, Any], counts: dict[str, int]) -> Entity:
        return Entity(
            metadata_id=row["metadata_id"],
            entity_id=row["entity_id"],
            friendly_name=row.get("friendly_name") or None,
            sensor_type=cls._sensor_type(row),
            unit=row.get("unit"),
            last_value=row.get("last_value"),
            last_updated_ts=row.get("last_updated_ts"),
            removed=is_removed(row.get("last_updated_ts"), row.get("newest_state")),
            correction_count=counts.get(row["entity_id"], 0),
        )

    @staticmethod
    def _is_missing_audit_table(err: pymysql.Error) -> bool:
        """Is this the audit table simply not existing yet?

        It is created during onboarding, so every read path has to work
        without it: before onboarding, and whenever the adapter is pointed at
        a recorder database purely to look.
        """
        return bool(err.args) and err.args[0] == _ER_NO_SUCH_TABLE

    def _correction_counts(self, entity_ids: list[str]) -> dict[str, int]:
        if not entity_ids:
            return {}
        # nosec B608 - placeholders is a run of "%s" markers sized to the
        # list; every entity id is bound as a parameter.
        placeholders = ", ".join(["%s"] * len(entity_ids))
        with self._cursor() as cur:
            try:
                cur.execute(
                    "SELECT entity_id, COUNT(*) AS n FROM state_corrections "
                    f"WHERE restored_at IS NULL AND entity_id IN ({placeholders}) "  # nosec B608  # nosec B608
                    "GROUP BY entity_id",
                    entity_ids,
                )
            except pymysql.Error as err:
                if self._is_missing_audit_table(err):
                    return {}
                raise
            return {r["entity_id"]: int(r["n"]) for r in cur.fetchall()}

    # -- history -----------------------------------------------------------

    def fetch_states(
        self,
        entity_id: str,
        start_ts: float,
        end_ts: float,
        limit: int = 20000,
        newest: bool = False,
    ) -> StateSeries:
        with self._cursor() as cur:
            order = "DESC" if newest else "ASC"
            cur.execute(
                f"""
                SELECT s.state_id, s.last_updated_ts AS ts, s.state
                  FROM states s
                  JOIN states_meta sm ON sm.metadata_id = s.metadata_id
                 WHERE sm.entity_id = %s
                   AND s.last_updated_ts >= %s
                   AND s.last_updated_ts < %s
                 ORDER BY s.last_updated_ts {order}
                 LIMIT %s
                """,  # nosec B608
                # One more than asked for, purely to detect that the window
                # held more rows than fit. The extra row is discarded below.
                (entity_id, start_ts, end_ts, limit + 1),
            )
            rows = cur.fetchall()

            try:
                cur.execute(
                    """
                    SELECT id, state_id, orig_state_value
                      FROM state_corrections
                     WHERE entity_id = %s AND restored_at IS NULL
                       AND state_ts >= %s AND state_ts < %s
                    """,
                    (entity_id, start_ts, end_ts),
                )
                corrected = {
                    r["state_id"]: (r["id"], r["orig_state_value"])
                    for r in cur.fetchall()
                    if r["state_id"] is not None
                }
            except pymysql.Error as err:
                if not self._is_missing_audit_table(err):
                    raise
                # No audit table yet, so nothing has been corrected and there
                # is nothing to mark on the graph.
                corrected = {}

        truncated = len(rows) > limit
        kept = list(rows[:limit])
        if newest:
            kept.reverse()
        points: list[StatePoint] = []
        for r in kept:
            mark = corrected.get(r["state_id"])
            points.append(
                StatePoint(
                    state_id=r["state_id"],
                    ts=float(r["ts"]),
                    value=r["state"],
                    numeric_value=to_float(r["state"]),
                    correction_id=mark[0] if mark else None,
                    original_value=mark[1] if mark else None,
                )
            )
        return StateSeries(points=points, truncated=truncated, limit=limit)

    # -- statistics --------------------------------------------------------

    def get_statistics_metadata(self, entity_id: str) -> StatisticsMetadata | None:
        cols = self._statistics_meta_columns()
        # mean_type arrived in schema 48. On anything older the sensor's mean
        # behaviour has to be inferred from has_mean instead.
        mean_type_expr = "stm.mean_type" if "mean_type" in cols else "NULL"
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT stm.id, stm.statistic_id, stm.has_sum,
                       stm.unit_of_measurement, {mean_type_expr} AS mean_type,
                       {"stm.has_mean" if "has_mean" in cols else "NULL"} AS has_mean
                  FROM statistics_meta stm
                 WHERE stm.statistic_id = %s
                """,  # nosec B608 - column names come from an introspected allowlist
                (entity_id,),
            )
            row = cur.fetchone()
        if not row:
            return None

        mean_type = row["mean_type"]
        if mean_type is None:
            # Pre-migration row, or a schema without the column: fall back to
            # has_mean, mapping it onto the arithmetic mean type.
            mean_type = 1 if row["has_mean"] else 0

        return StatisticsMetadata(
            id=int(row["id"]),
            statistic_id=row["statistic_id"],
            mean_type=int(mean_type),
            has_sum=bool(row["has_sum"]),
            unit_of_measurement=row["unit_of_measurement"],
        )

    def fetch_readings(self, entity_id: str, start_ts: float, end_ts: float) -> list[Reading]:
        with self._cursor() as cur:
            return self._readings_with(cur, entity_id, start_ts, end_ts)

    @staticmethod
    def _reading_rows(cur: Any, entity_id: str, start_ts: float, end_ts: float) -> list[Any]:
        """Readings for a window, on a caller-supplied cursor.

        Taking the cursor matters: during a correction this has to run inside
        the same transaction as the states UPDATE, so that it sees the
        corrected value rather than the one being replaced.
        """
        # The reading in effect when the window opened. Home Assistant carries
        # this one in, and both the time-weighted mean and the extremes change
        # if it is left out.
        cur.execute(
            """
            SELECT s.state, s.last_updated_ts, a.shared_attrs,
                   stm.unit_of_measurement AS statistics_unit
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
              LEFT JOIN state_attributes a ON a.attributes_id = s.attributes_id
              LEFT JOIN statistics_meta stm ON stm.statistic_id = sm.entity_id
             WHERE sm.entity_id = %s
               AND s.last_updated_ts < %s
             ORDER BY s.last_updated_ts DESC
             LIMIT 1
            """,
            (entity_id, start_ts),
        )
        # Whatever state came last is what was in effect when the window opened,
        # as in Home Assistant: after an outage there is no carried-in reading,
        # and one older than the outage is not reached for.
        rows = list(cur.fetchall())

        cur.execute(
            """
            SELECT s.state, s.last_updated_ts, a.shared_attrs,
                   stm.unit_of_measurement AS statistics_unit
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
              LEFT JOIN state_attributes a ON a.attributes_id = s.attributes_id
              LEFT JOIN statistics_meta stm ON stm.statistic_id = sm.entity_id
             WHERE sm.entity_id = %s
               AND s.last_updated_ts >= %s
               AND s.last_updated_ts < %s
               AND s.state NOT IN ('unknown', 'unavailable')
             ORDER BY s.last_updated_ts
            """,
            (entity_id, start_ts, end_ts),
        )
        rows.extend(cur.fetchall())
        return rows

    @classmethod
    def _readings_with(
        cls, cur: Any, entity_id: str, start_ts: float, end_ts: float
    ) -> list[Reading]:
        """The readings of a window as numbers, the one carried in first."""
        readings: list[Reading] = []
        for row in cls._reading_rows(cur, entity_id, start_ts, end_ts):
            value = statistics_value(row)
            if value is None:
                continue
            readings.append(Reading(value=value, ts=float(row["last_updated_ts"])))
        return readings

    def _steps(
        self,
        cur: Any,
        entity_id: str,
        rows: list[StatisticsRow],
        affected: list[bool],
        width: float,
        old_values: dict[float, str] | None,
        total_increasing: bool,
        opening: float | None = None,
    ) -> list[tuple[float, float] | None] | None:
        """For each affected row, what its readings add to the total now and before.

        `old_values` maps the time of each reading being changed to the state it had.
        None when the caller has no such record: the rows are then worked out from
        their last reading alone. `opening` is where the first row's window starts when
        its chain continues from an hourly anchor.
        """
        if old_values is None:
            return None
        return [
            window_steps(
                self._reading_rows(
                    cur,
                    entity_id,
                    # The first row stands for everything since the anchor, purged or not.
                    opening if opening is not None and index == 0 else row.start_ts,
                    row.start_ts + width,
                ),
                old_values,
                total_increasing,
            )
            if recalculate
            else None
            for index, (row, recalculate) in enumerate(zip(rows, affected, strict=True))
        ]

    def fetch_statistics(
        self,
        metadata_id: int,
        start_ts: float,
        end_ts: float,
        short_term: bool = False,
    ) -> list[StatisticsRow]:
        with self._cursor() as cur:
            return self._statistics_with(cur, metadata_id, start_ts, end_ts, short_term)

    def _statistics_with(
        self,
        cur: Any,
        metadata_id: int,
        start_ts: float,
        end_ts: float,
        short_term: bool = False,
    ) -> list[StatisticsRow]:
        table = "statistics_short_term" if short_term else "statistics"
        cols = self._statistics_columns(table)
        # mean_weight arrived in schema 53; selecting it unconditionally would
        # break every older installation.
        mean_weight = "mean_weight" if "mean_weight" in cols else "NULL AS mean_weight"

        cur.execute(
            f"""
            SELECT id, metadata_id, start_ts, mean, {mean_weight},
                   min, max, state, sum
              FROM {table}
             WHERE metadata_id = %s AND start_ts >= %s AND start_ts < %s
             ORDER BY start_ts
            """,  # nosec B608 - table and columns come from fixed values above
            (metadata_id, start_ts, end_ts),
        )
        return [
            StatisticsRow(
                id=int(r["id"]),
                metadata_id=int(r["metadata_id"]),
                start_ts=float(r["start_ts"]),
                mean=r["mean"],
                mean_weight=r["mean_weight"],
                min=r["min"],
                max=r["max"],
                state=r["state"],
                sum=r["sum"],
            )
            for r in cur.fetchall()
        ]

    def _statistics_columns(self, table: str) -> set[str]:
        """Columns present on a statistics table, cached per table."""
        if table not in self._statistics_columns_cache:
            with self._cursor() as cur:
                cur.execute(
                    "SELECT column_name AS c FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s",
                    (self._config.name, table),
                )
                self._statistics_columns_cache[table] = {r["c"].lower() for r in cur.fetchall()}
        return self._statistics_columns_cache[table]

    # -- audit trail -------------------------------------------------------

    @staticmethod
    def _row_to_correction(r: dict[str, Any]) -> Correction:
        return Correction(
            id=r["id"],
            entity_id=r["entity_id"],
            sensor_type=SensorType(r["sensor_type"]),
            state_id=r["state_id"],
            state_ts=float(r["state_ts"]),
            original_value=r["orig_state_value"],
            corrected_value=r["corrected_value"],
            quality=Quality(r["quality"]),
            note=r["note"],
            created_at=r["created_at"].isoformat() if r["created_at"] else "",
            created_by=r["created_by"],
            restored_at=r["restored_at"].isoformat() if r["restored_at"] else None,
            restored_by=r["restored_by"],
            stats_corrected=bool(r["stats_corrected"]),
            dismissed_at=r["dismissed_at"].isoformat() if r["dismissed_at"] else None,
            dismissed_by=r["dismissed_by"],
        )

    def list_corrections(
        self,
        entity_id: str | None = None,
        include_restored: bool = True,
        limit: int = 500,
    ) -> list[Correction]:
        clauses: list[str] = []
        params: list[Any] = []
        if entity_id:
            clauses.append("entity_id = %s")
            params.append(entity_id)
        if not include_restored:
            clauses.append("restored_at IS NULL")
        # nosec B608 - clauses holds only the fixed fragments appended above;
        # entity_id and limit are bound as parameters.
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_CORRECTION_COLUMNS} FROM state_corrections "
                f"{where} ORDER BY created_at DESC, id DESC LIMIT %s",  # nosec B608
                params,
            )
            return [self._row_to_correction(r) for r in cur.fetchall()]

    def get_correction(self, correction_id: int) -> Correction:
        # nosec B608 - _CORRECTION_COLUMNS is a module constant; the id is bound.
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_CORRECTION_COLUMNS} FROM state_corrections WHERE id = %s",  # nosec B608
                (correction_id,),
            )
            row = cur.fetchone()
        if not row:
            raise NotFound(f"No correction with id {correction_id}")
        return self._row_to_correction(row)

    # -- statistics recomputation ------------------------------------------

    def _recompute_measurement_statistics(
        self, cur: Any, entity_id: str, stats_metadata_id: int, state_ts: float
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        """Bring both statistics tables back in line with the corrected states.

        Must be called inside the correction's transaction and *after* the
        states UPDATE, so the readings it aggregates are the corrected ones.

        Every 5-minute bucket the reading was in effect for is rebuilt, not
        just its own. Home Assistant carries the last state before a bucket
        into it, because that is the value in effect when the bucket opened —
        so a corrected reading belongs to its own bucket and to every one
        after it up to the one the next state falls in. For a sensor that
        reports every few minutes that is two buckets; a sensor reporting
        every half hour has seven. Rebuilding only the first left the spike
        sitting in the next bucket's minimum, and from there in the hour's.

        Returns the original values of the affected rows, for the audit record,
        plus how many rows were updated.
        """
        short_start = bucket_start(state_ts, SHORT_TERM_SECONDS)
        # A reading is in effect until the next state, so the corrected one is
        # carried into every bucket up to and including the one that next
        # state falls in. A sensor that reports every few minutes needs two
        # buckets; one that reports every half hour needs seven.
        next_ts = self._next_state_ts(cur, entity_id, state_ts)
        last_start = (
            bucket_start(next_ts, SHORT_TERM_SECONDS)
            if next_ts is not None
            else self._last_short_term_start(cur, stats_metadata_id)
        )
        affected_starts = [short_start, short_start + SHORT_TERM_SECONDS]
        while last_start is not None and affected_starts[-1] < last_start:
            affected_starts.append(affected_starts[-1] + SHORT_TERM_SECONDS)

        originals_short: dict[str, Any] = {}
        before_short: dict[float, MeasurementBucket] = {}
        updated = 0

        # One query for every row there is, not one per bucket: after a long silence
        # most of the buckets a reading is held into have no row at all. (From the top of
        # the first hour: an hour's mean is made from all of its buckets.)
        stored_short: dict[float, StatisticsRow] = {}
        for r in self._statistics_with(
            cur,
            stats_metadata_id,
            bucket_start(affected_starts[0], HOURLY_SECONDS),
            bucket_start(affected_starts[-1], HOURLY_SECONDS) + HOURLY_SECONDS,
            short_term=True,
        ):
            stored_short[bucket_start(r.start_ts, SHORT_TERM_SECONDS)] = r

        for index, start in enumerate(affected_starts):
            found = stored_short.get(start)
            existing = [] if found is None else [found]
            if not existing:
                # Normal rather than an error: statistics_short_term is purged
                # after ten days while the hourly rows are kept forever, so an
                # older correction simply has no 5-minute bucket to fix.
                continue

            readings = self._readings_with(cur, entity_id, start, start + SHORT_TERM_SECONDS)
            rebuilt = recompute_short_term(readings, start)
            row = existing[0]
            before_short[start] = MeasurementBucket(
                start,
                None if row.mean is None else float(row.mean),
                None if row.min is None else float(row.min),
                None if row.max is None else float(row.max),
            )
            if index == 0:
                originals_short = {"mean": row.mean, "min": row.min, "max": row.max}
            cur.execute(
                "UPDATE statistics_short_term SET mean = %s, min = %s, max = %s WHERE id = %s",
                (rebuilt.mean, rebuilt.min, rebuilt.max, row.id),
            )
            updated += cur.rowcount
            stored_short[start] = replace(row, mean=rebuilt.mean, min=rebuilt.min, max=rebuilt.max)

        # The buckets can straddle an hour boundary, so every hour they
        # touch is summarised again.
        # The hours are made from the rows as they now stand, the rebuilt ones included.
        stored_short_by_hour: dict[float, list[StatisticsRow]] = {}
        for r in stored_short.values():
            stored_short_by_hour.setdefault(bucket_start(r.start_ts, HOURLY_SECONDS), []).append(r)
        hours = sorted({bucket_start(s, HOURLY_SECONDS) for s in affected_starts})
        originals_hourly: dict[str, Any] = {}

        stored_hourly = {
            bucket_start(r.start_ts, HOURLY_SECONDS): r
            for r in self._statistics_with(
                cur, stats_metadata_id, hours[0], hours[-1] + HOURLY_SECONDS
            )
        }

        for index, hour_start in enumerate(hours):
            hourly_row = stored_hourly.get(hour_start)
            if hourly_row is None:
                continue
            if index == 0:
                originals_hourly = {
                    "mean": hourly_row.mean,
                    "min": hourly_row.min,
                    "max": hourly_row.max,
                }

            siblings = sorted(
                stored_short_by_hour.get(hour_start, []), key=lambda row: row.start_ts
            )
            if siblings:
                # The stored 5-minute rows are exactly what Home Assistant
                # averaged, and the rebuilt ones are already among them.
                buckets = [
                    MeasurementBucket(
                        start_ts=row.start_ts,
                        mean=None if row.mean is None else float(row.mean),
                        min=None if row.min is None else float(row.min),
                        max=None if row.max is None else float(row.max),
                    )
                    for row in siblings
                ]
            else:
                # The 5-minute rows have been purged, so the hour is
                # reconstructed from raw states the way Home Assistant would
                # have built it. Exact while the states themselves survive.
                buckets = []
                offset = 0.0
                while offset < HOURLY_SECONDS:
                    sub_start = hour_start + offset
                    sub_readings = self._readings_with(
                        cur, entity_id, sub_start, sub_start + SHORT_TERM_SECONDS
                    )
                    if sub_readings:
                        buckets.append(recompute_short_term(sub_readings, sub_start))
                    offset += SHORT_TERM_SECONDS

            if siblings and self._hour_is_partial(cur, stats_metadata_id, hour_start, buckets):
                summary = amend_partial_hour(
                    MeasurementBucket(
                        hour_start,
                        None if hourly_row.mean is None else float(hourly_row.mean),
                        None if hourly_row.min is None else float(hourly_row.min),
                        None if hourly_row.max is None else float(hourly_row.max),
                    ),
                    buckets,
                    before_short,
                )
            else:
                summary = summarise_hourly(buckets, hour_start)
            cur.execute(
                "UPDATE statistics SET mean = %s, min = %s, max = %s WHERE id = %s",
                (summary.mean, summary.min, summary.max, hourly_row.id),
            )
            updated += cur.rowcount

        return originals_short, originals_hourly, updated

    # -- counter cascade ----------------------------------------------------

    def _last_reading_in(
        self, cur: Any, entity_id: str, start_ts: float, end_ts: float
    ) -> float | None:
        """The meter reading a bucket ends on, which is what it stores as state."""
        readings = self._readings_with(cur, entity_id, start_ts, end_ts)
        inside = [r for r in readings if r.ts >= start_ts]
        if inside:
            return inside[-1].value
        # No reading of its own: the one held over from before is what the
        # bucket ends on.
        return readings[-1].value if readings else None

    @staticmethod
    def _next_state_ts(cur: Any, entity_id: str, after_ts: float) -> float | None:
        """When the entity's next state after `after_ts` was recorded, if there is one."""
        cur.execute(
            """
            SELECT MIN(s.last_updated_ts) AS ts
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
             WHERE sm.entity_id = %s AND s.last_updated_ts > %s
            """,
            (entity_id, after_ts),
        )
        row = cur.fetchone()
        return None if row is None or row["ts"] is None else float(row["ts"])

    @staticmethod
    def _is_total_increasing(cur: Any, entity_id: str) -> bool:
        """Whether a drop in this counter's readings is a meter reset, from its attributes."""
        cur.execute(
            """
            SELECT a.shared_attrs
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
              JOIN state_attributes a ON a.attributes_id = s.attributes_id
             WHERE sm.entity_id = %s
             ORDER BY s.last_updated_ts DESC
             LIMIT 1
            """,
            (entity_id,),
        )
        row = cur.fetchone()
        return is_total_increasing(None if row is None else row["shared_attrs"])

    @staticmethod
    def _hour_is_partial(
        cur: Any, stats_metadata_id: int, hour_start: float, buckets: list[MeasurementBucket]
    ) -> bool:
        """Whether the recorder's purge has taken the start of this hour's 5-minute rows.

        True for the oldest hour that still has any, when its first bucket is not at
        the top of the hour and an earlier hourly row shows the sensor has a past.
        Its stored row was made from all twelve.
        """
        if not buckets or min(b.start_ts for b in buckets) <= hour_start:
            return False
        cur.execute(
            "SELECT MIN(start_ts) AS ts FROM statistics_short_term WHERE metadata_id = %s",
            (stats_metadata_id,),
        )
        row = cur.fetchone()
        if row is None or row["ts"] is None or float(row["ts"]) < hour_start:
            return False
        # A sensor's own first hour is short too, but nothing was purged from it.
        cur.execute(
            "SELECT 1 AS found FROM statistics WHERE metadata_id = %s AND start_ts < %s LIMIT 1",
            (stats_metadata_id, hour_start),
        )
        return cur.fetchone() is not None

    @staticmethod
    def _last_short_term_start(cur: Any, stats_metadata_id: int) -> float | None:
        cur.execute(
            "SELECT MAX(start_ts) AS ts FROM statistics_short_term WHERE metadata_id = %s",
            (stats_metadata_id,),
        )
        row = cur.fetchone()
        return None if row is None or row["ts"] is None else float(row["ts"])

    @staticmethod
    def _with_held_rows(
        dirty: frozenset[float],
        rows: list[StatisticsRow],
        width: float,
        held: tuple[tuple[float, float | None], ...],
    ) -> frozenset[float]:
        """`dirty` plus every row a corrected reading is held into.

        A reading is in effect until the next state, so every row from the
        corrected one up to the one that next state falls in carries it, and
        the first row after it is the one whose increase is measured from it.
        `held` pairs each correction's time with when the next state was
        recorded; None when nothing followed, which holds the reading through
        every later row.
        """
        marked = set(dirty)
        for corrected, until in held:
            first = bucket_start(corrected, width)
            last = None if until is None else bucket_start(until, width)
            marked.update(
                row.start_ts
                for row in rows
                if row.start_ts >= first and (last is None or row.start_ts <= last)
            )
            if last is not None:
                # With the next state's own row purged, the first one left after it is
                # where the change shows.
                after = [row.start_ts for row in rows if row.start_ts >= last]
                if after:
                    marked.add(min(after))
        return frozenset(marked)

    @staticmethod
    def _write_totals(cur: Any, table: str, updates: list[tuple[Any, ...]]) -> None:
        """Write (state, sum, id) rows, many to a statement.

        pymysql's executemany sends an UPDATE once per row, and a cascade
        through a year of totals is many thousands of round trips that way.
        """
        for offset in range(0, len(updates), WRITE_BATCH_ROWS):
            chunk = updates[offset : offset + WRITE_BATCH_ROWS]
            cases = " ".join(["WHEN %s THEN %s"] * len(chunk))
            ids = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"UPDATE {table} SET state = CASE id {cases} END, "  # nosec B608
                f"sum = CASE id {cases} END WHERE id IN ({ids})",
                [value for state, _, row_id in chunk for value in (row_id, state)]
                + [value for _, total, row_id in chunk for value in (row_id, total)]
                + [row_id for _, _, row_id in chunk],
            )

    def _statistics_before(
        self, cur: Any, metadata_id: int, ts: float, short_term: bool = False
    ) -> StatisticsRow | None:
        """The last total before `ts`, however far back a gap puts it."""
        table = "statistics_short_term" if short_term else "statistics"
        cur.execute(
            f"SELECT start_ts FROM {table} WHERE metadata_id = %s AND start_ts < %s "  # nosec B608
            "AND sum IS NOT NULL ORDER BY start_ts DESC LIMIT 1",
            (metadata_id, ts),
        )
        found = cur.fetchone()
        if found is None:
            return None
        start = float(found["start_ts"])
        return self._statistics_with(cur, metadata_id, start, ts, short_term=short_term)[0]

    def _cascade_table(
        self,
        cur: Any,
        entity_id: str,
        stats_metadata_id: int,
        from_ts: float,
        width: float,
        table: str,
        total_increasing: bool,
        dirty: frozenset[float] = frozenset(),
        stored_anchor: float | None = None,
        held: tuple[tuple[float, float | None], ...] = (),
        old_values: dict[float, str] | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Correct one statistics table's running totals from `from_ts` on.

        The buckets containing corrections (`dirty`, or else the one at
        `from_ts`) and the one after each have their increase worked out from
        raw states; every later bucket keeps the increase it was stored with,
        so an adjustment made to a total is not undone.
        """
        short_term = table == "statistics_short_term"

        rows = self._statistics_with(
            cur, stats_metadata_id, from_ts, 2_000_000_000, short_term=short_term
        )
        if not rows:
            return {}, 0

        # Where the chain is picked up: the last total before the correction,
        # which nobody disputes. With no earlier 5-minute row (purged), the
        # hour before the first one holds it.
        previous = self._statistics_before(cur, stats_metadata_id, from_ts, short_term=short_term)
        # Readings made after an hourly anchor, in 5-minute buckets that were purged, still
        # belong to the first row that survives: its total carries them.
        opening: float | None = None
        if previous is None and short_term:
            opening = bucket_start(rows[0].start_ts, HOURLY_SECONDS)
            previous = self._statistics_before(cur, stats_metadata_id, opening)
        originals = {"state": rows[0].state, "sum": rows[0].sum}
        dirty = dirty or frozenset({from_ts})
        dirty = self._with_held_rows(dirty, rows, width, held)

        affected = affected_by(
            [row.start_ts for row in rows], dirty, previous.start_ts if previous else None
        )
        states: list[float | None] = []
        for row, recalculate in zip(rows, affected, strict=True):
            state = row.state
            if recalculate:
                reading = self._last_reading_in(cur, entity_id, row.start_ts, row.start_ts + width)
                if reading is not None:
                    state = reading
            states.append(None if state is None else float(state))

        # The anchor's own total may have been rewritten just before this.
        anchor = None
        if previous is not None:
            stored = previous.sum if stored_anchor is None else stored_anchor
            anchor = CounterBucket(previous.start_ts, previous.state, stored)
        rebuilt = shift_totals(
            [CounterBucket(row.start_ts, row.state, row.sum) for row in rows],
            states,
            affected,
            anchor,
            previous.sum if previous else None,
            total_increasing,
            steps=self._steps(
                cur, entity_id, rows, affected, width, old_values, total_increasing, opening
            ),
        )

        updates = [
            (bucket.state, bucket.sum, row.id) for bucket, row in zip(rebuilt, rows, strict=True)
        ]
        self._write_totals(cur, table, updates)
        return originals, len(updates)

    def _hourly_updates(
        self,
        cur: Any,
        entity_id: str,
        stats_metadata_id: int,
        from_ts: float,
        until_ts: float,
        dirty_hours: frozenset[float],
        total_increasing: bool,
        held: tuple[tuple[float, float | None], ...] = (),
        old_values: dict[float, str] | None = None,
        stored_anchor: float | None = None,
    ) -> list[tuple[Any, Any, int]]:
        """(state, sum, id) for the hourly rows from `from_ts` to `until_ts`."""
        rows = self._statistics_with(cur, stats_metadata_id, from_ts, until_ts)
        dirty_hours = self._with_held_rows(dirty_hours, rows, HOURLY_SECONDS, held)
        short_term = self._statistics_with(
            cur, stats_metadata_id, from_ts, until_ts, short_term=True
        )
        last_of_hour: dict[float, CounterBucket] = {}
        for row in short_term:
            hour = bucket_start(row.start_ts, HOURLY_SECONDS)
            last_of_hour[hour] = CounterBucket(row.start_ts, row.state, row.sum)

        previous = self._statistics_before(cur, stats_metadata_id, from_ts)
        affected = affected_by(
            [row.start_ts for row in rows], dirty_hours, previous.start_ts if previous else None
        )
        states: list[float | None] = []
        for row, recalculate in zip(rows, affected, strict=True):
            state = row.state
            if recalculate and row.start_ts not in last_of_hour:
                reading = self._last_reading_in(
                    cur, entity_id, row.start_ts, row.start_ts + HOURLY_SECONDS
                )
                if reading is not None:
                    state = reading
            states.append(None if state is None else float(state))

        rebuilt = shift_totals(
            [CounterBucket(row.start_ts, row.state, row.sum) for row in rows],
            states,
            affected,
            CounterBucket(
                previous.start_ts,
                previous.state,
                previous.sum if stored_anchor is None else stored_anchor,
            )
            if previous
            else None,
            previous.sum if previous else None,
            total_increasing=total_increasing,
            copied=last_of_hour,
            steps=self._steps(
                cur,
                entity_id,
                rows,
                [
                    a and row.start_ts not in last_of_hour
                    for row, a in zip(rows, affected, strict=True)
                ],
                HOURLY_SECONDS,
                old_values,
                total_increasing,
            ),
        )
        return [(b.state, b.sum, row.id) for b, row in zip(rebuilt, rows, strict=True)]

    def _recompute_counter_statistics(
        self,
        cur: Any,
        entity_id: str,
        stats_metadata_id: int,
        state_ts: float,
        total_increasing: bool | None = None,
        also: frozenset[float] = frozenset(),
        old_values: dict[float, str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], int, float | None]:
        """Correct a counter's statistics and every running total after it.

        A counter's `sum` is cumulative, so a wrong reading does not merely
        spoil its own bucket: every later total carries the error forward. On
        the seeded fixture a single spike inflates the final total by a hundred
        thousand kilowatt-hours, which is the energy-dashboard damage the
        design document calls the most severe case.

        The two tables are handled differently, because Home Assistant derives
        them differently. The 5-minute chain is rebuilt from the corrected
        readings. The hourly rows are then *copied* from the last 5-minute row
        of each hour — never summed — which is the rule established against a
        live recorder. Only when the 5-minute rows have been purged does the
        hourly chain have to be rebuilt from its own readings.
        """
        if total_increasing is None:
            total_increasing = self._is_total_increasing(cur, entity_id)
        short_start = bucket_start(state_ts, SHORT_TERM_SECONDS)
        hour_start = bucket_start(state_ts, HOURLY_SECONDS)
        dirty = also | {short_start}
        dirty_hours = frozenset(bucket_start(ts, HOURLY_SECONDS) for ts in dirty)
        # Where each corrected reading stops being the one in effect.
        held = tuple(
            (when, self._next_state_ts(cur, entity_id, after))
            for when, after in [(short_start, state_ts)]
            + [(start, start + SHORT_TERM_SECONDS - 0.001) for start in sorted(also)]
        )

        # Read before anything is rewritten: these go in the audit record.
        hourly = self._statistics_with(cur, stats_metadata_id, hour_start, 2_000_000_000)

        # A correction older than the 5-minute history: the hourly totals up
        # to where that history starts come first, for it to continue from.
        stored_anchor: float | None = None
        hourly_from = hour_start
        if self._statistics_before(cur, stats_metadata_id, short_start, short_term=True) is None:
            first = self._statistics_with(
                cur, stats_metadata_id, short_start, 2_000_000_000, short_term=True
            )
            if first:
                boundary = bucket_start(first[0].start_ts, HOURLY_SECONDS)
                before = [r for r in hourly if r.start_ts < boundary]
                stored_anchor = before[-1].sum if before else None
                # Those hours are done; the rest continue from them.
                hourly_from = boundary
                self._write_totals(
                    cur,
                    "statistics",
                    self._hourly_updates(
                        cur,
                        entity_id,
                        stats_metadata_id,
                        hour_start,
                        boundary,
                        dirty_hours,
                        total_increasing,
                        held,
                        old_values,
                    ),
                )

        originals_short, short_rows = self._cascade_table(
            cur,
            entity_id,
            stats_metadata_id,
            short_start,
            SHORT_TERM_SECONDS,
            "statistics_short_term",
            total_increasing,
            dirty,
            stored_anchor,
            held,
            old_values,
        )

        if not hourly:
            return originals_short, {}, short_rows, None

        originals_hourly: dict[str, Any] = {
            "state": hourly[0].state,
            "sum": hourly[0].sum,
        }
        original_final_sum = hourly[-1].sum

        updates = self._hourly_updates(
            cur,
            entity_id,
            stats_metadata_id,
            hourly_from,
            2_000_000_000,
            dirty_hours,
            total_increasing,
            held,
            old_values,
            stored_anchor,
        )

        self._write_totals(cur, "statistics", updates)

        # How far the running total moved, for the audit trail.
        refreshed = self._statistics_with(cur, stats_metadata_id, hour_start, 2_000_000_000)
        delta: float | None = None
        if refreshed and refreshed[-1].sum is not None and original_final_sum is not None:
            delta = float(original_final_sum) - float(refreshed[-1].sum)

        return originals_short, originals_hourly, short_rows + len(updates), delta

    def fetch_hourly_extremes(
        self, since_ts: float, entity_id: str | None = None
    ) -> list[HourlyExtreme]:
        with self._cursor() as cur:
            started = time.monotonic()
            oldest_of = "" if entity_id is None else " WHERE sm.entity_id = %s"
            # Not MIN(): in a correlated subquery MariaDB reads every reading
            # of the sensor to find it. This reads the first index entry.
            cur.execute(
                "SELECT sm.entity_id, (SELECT x.last_updated_ts FROM states x "
                "WHERE x.metadata_id = sm.metadata_id "
                "ORDER BY x.metadata_id, x.last_updated_ts LIMIT 1) AS oldest "
                f"FROM states_meta sm{oldest_of}",  # nosec B608
                () if entity_id is None else (entity_id,),
            )
            oldest = {
                r["entity_id"]: float(r["oldest"])
                for r in cur.fetchall()
                if r["oldest"] is not None
            }
            if entity_id is None:
                _LOGGER.info("Oldest reading per sensor took %.1fs", time.monotonic() - started)
            if not oldest:
                return []
            since = max(since_ts, min(oldest.values()) - 3600)
            only = "" if entity_id is None else " AND stm.statistic_id = %s"
            # A day at a time. Asked for all at once, MariaDB reads the whole
            # table (years of it) and sorts, which on a small board takes
            # longer than the read timeout allows. A day is a short walk of
            # the start_ts index. The last slice is open-ended.
            found: list[dict[str, Any]] = []
            start, newest = since, time.time() - 86400
            while True:
                last = start >= newest
                until = "" if last else " AND s.start_ts < %s"
                params: list[Any] = [start] if last else [start, start + 86400]
                if entity_id is not None:
                    params.append(entity_id)
                cur.execute(
                    f"""
                    SELECT stm.statistic_id, s.start_ts, s.min, s.max, s.sum
                      FROM statistics s
                      JOIN statistics_meta stm ON stm.id = s.metadata_id
                     WHERE stm.source = 'recorder' AND s.start_ts >= %s{until}{only}
                    """,  # nosec B608
                    params,
                )
                found.extend(cur.fetchall())
                if last:
                    break
                start += 86400

        found.sort(key=lambda r: (r["statistic_id"], r["start_ts"]))
        return [
            HourlyExtreme(
                entity_id=r["statistic_id"],
                start_ts=float(r["start_ts"]),
                min=r["min"],
                max=r["max"],
                sum=r["sum"],
            )
            for r in found
            if r["statistic_id"] in oldest
            and float(r["start_ts"]) > oldest[r["statistic_id"]] - 3600
        ]

    def fetch_sensor_traits(self, entity_id: str | None = None) -> dict[str, SensorTraits]:
        only = "" if entity_id is None else " AND stm.statistic_id = %s"
        with self._cursor() as cur:
            # The latest state of each sensor first, then their attributes by
            # id: asking for both in one join let MariaDB repeat the lookup
            # for far more rows than there are sensors.
            cur.execute(
                f"""
                SELECT stm.statistic_id, stm.unit_of_measurement AS unit,
                       (SELECT x.state_id FROM states x
                         WHERE x.metadata_id = sm.metadata_id
                         ORDER BY x.last_updated_ts DESC LIMIT 1) AS state_id
                  FROM statistics_meta stm
                  JOIN states_meta sm ON sm.entity_id = stm.statistic_id
                 WHERE stm.source = 'recorder'{only}
                """,  # nosec B608
                () if entity_id is None else (entity_id,),
            )
            sensors = cur.fetchall()
            ids = [r["state_id"] for r in sensors if r["state_id"] is not None]
            attributes: dict[int, str | None] = {}
            if ids:
                marks = ",".join(["%s"] * len(ids))
                cur.execute(
                    "SELECT s.state_id, sa.shared_attrs FROM states s "
                    "JOIN state_attributes sa ON sa.attributes_id = s.attributes_id "
                    f"WHERE s.state_id IN ({marks})",  # nosec B608
                    ids,
                )
                attributes = {r["state_id"]: r["shared_attrs"] for r in cur.fetchall()}
        return {
            r["statistic_id"]: SensorTraits(
                device_class_of(attributes.get(r["state_id"])),
                r["unit"],
                source_of(attributes.get(r["state_id"])),
            )
            for r in sensors
        }

    def counter_cascade_scope(self, entity_id: str, state_ts: float) -> dict[str, int]:
        """How many statistics rows a counter correction here would rewrite.

        Shown to the user before they commit, because an energy correction can
        reach a very long way: the hourly table is never purged, so an old
        reading can carry its error through years of totals.
        """
        metadata = self.get_statistics_metadata(entity_id)
        if metadata is None:
            return {"short_term": 0, "hourly": 0}

        with self._cursor() as cur:
            short = self._statistics_with(
                cur,
                metadata.id,
                bucket_start(state_ts, SHORT_TERM_SECONDS),
                2_000_000_000,
                short_term=True,
            )
            hourly = self._statistics_with(
                cur, metadata.id, bucket_start(state_ts, HOURLY_SECONDS), 2_000_000_000
            )
        return {"short_term": len(short), "hourly": len(hourly)}

    # -- writes ------------------------------------------------------------

    def _apply_one_correction(
        self,
        cur: Any,
        *,
        entity_id: str,
        sensor_type: SensorType,
        stats_metadata: StatisticsMetadata | None,
        state_id: int,
        expected_original: str | None,
        new_value: str,
        quality: Quality,
        note: str | None,
        created_by: str,
        cascade_counter: bool = True,
    ) -> int:
        """Correct one row on an already-open transaction. Returns the audit id.

        This is the single unit of work shared by apply_correction (one row,
        its own transaction) and apply_bulk_correction (many rows, one shared
        transaction, applied in chronological order). Nothing here opens or
        closes a transaction — the caller owns that.
        """
        # Lock the target row and confirm it is the one the user saw.
        cur.execute(
            """
            SELECT s.state_id, s.state, s.last_updated_ts, sm.entity_id
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
             WHERE s.state_id = %s
             FOR UPDATE
            """,
            (state_id,),
        )
        row = cur.fetchone()
        if not row:
            raise NotFound(f"No states row with id {state_id}")
        if row["entity_id"] != entity_id:
            raise NotFound(f"States row {state_id} belongs to {row['entity_id']}, not {entity_id}")
        if expected_original is not None and row["state"] != expected_original:
            raise ConcurrentModification(
                f"This value changed since you loaded it: it now reads "
                f"'{row['state']}', not '{expected_original}'. Reload the graph "
                "and try again."
            )
        require_numeric_state(row["state"])

        ts = float(row["last_updated_ts"])
        state_dt = datetime.fromtimestamp(ts, tz=UTC).replace(tzinfo=None)

        # Audit first: if the UPDATE below fails, this rolls back with it
        # and the database is left untouched (design document, 9.9).
        cur.execute(
            """
            INSERT INTO state_corrections
              (entity_id, sensor_type, state_id, state_ts, state_dt,
               orig_state_value, corrected_value, quality, note,
               created_by, created_at, stats_corrected)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, UTC_TIMESTAMP(), 0)
            """,
            (
                entity_id,
                sensor_type.value,
                state_id,
                ts,
                state_dt,
                row["state"],
                new_value,
                quality.value,
                note,
                created_by,
            ),
        )
        correction_id = cur.lastrowid

        cur.execute(
            "UPDATE states SET state = %s WHERE state_id = %s",
            (new_value, state_id),
        )
        if cur.rowcount != 1:
            raise NotFound(f"States row {state_id} disappeared mid-transaction")

        deferred = sensor_type is SensorType.COUNTER and not cascade_counter
        if stats_metadata is not None and not deferred:
            # Only now, with the corrected value committed to this
            # transaction, can the buckets be rebuilt from it.
            cascade_delta: float | None = None
            cascade_rows: int | None = None
            if sensor_type is SensorType.COUNTER:
                (
                    originals_short,
                    originals_hourly,
                    cascade_rows,
                    cascade_delta,
                ) = self._recompute_counter_statistics(
                    cur, entity_id, stats_metadata.id, ts, old_values={ts: row["state"]}
                )
            else:
                originals_short, originals_hourly, _ = self._recompute_measurement_statistics(
                    cur, entity_id, stats_metadata.id, ts
                )
            # The originals are recorded on the same audit row, so a
            # restore can put the statistics back exactly as they were
            # rather than recomputing and hoping.
            cur.execute(
                """
                UPDATE state_corrections SET
                  orig_sst_mean = %s, orig_sst_min = %s, orig_sst_max = %s,
                  orig_sst_state = %s, orig_sst_sum = %s,
                  orig_stat_mean = %s, orig_stat_min = %s, orig_stat_max = %s,
                  orig_stat_state = %s, orig_stat_sum = %s,
                  sum_delta_applied = %s, cascade_rows_updated = %s,
                  stats_corrected = 1
                WHERE id = %s
                """,
                (
                    originals_short.get("mean"),
                    originals_short.get("min"),
                    originals_short.get("max"),
                    originals_short.get("state"),
                    originals_short.get("sum"),
                    originals_hourly.get("mean"),
                    originals_hourly.get("min"),
                    originals_hourly.get("max"),
                    originals_hourly.get("state"),
                    originals_hourly.get("sum"),
                    cascade_delta,
                    cascade_rows,
                    correction_id,
                ),
            )

        return int(correction_id)

    def apply_correction(
        self,
        *,
        entity_id: str,
        state_id: int,
        expected_original: str | None,
        new_value: str,
        quality: Quality,
        note: str | None,
        created_by: str,
        recompute_statistics: bool = False,
    ) -> Correction:
        # Resolved before the transaction opens so no second connection is
        # needed while a row lock is held.
        sensor_type = self.get_entity(entity_id).sensor_type
        stats_metadata = self.get_statistics_metadata(entity_id) if recompute_statistics else None
        sensor_type = effective_sensor_type(sensor_type, stats_metadata)

        with self._transaction() as cur:
            correction_id = self._apply_one_correction(
                cur,
                entity_id=entity_id,
                sensor_type=sensor_type,
                stats_metadata=stats_metadata,
                state_id=state_id,
                expected_original=expected_original,
                new_value=new_value,
                quality=quality,
                note=note,
                created_by=created_by,
            )

        return self.get_correction(correction_id)

    def _restore_statistics(
        self, cur: Any, correction: dict[str, Any], stats_metadata_id: int
    ) -> None:
        """Write the statistics values recorded at correction time back.

        Both rows are addressed by (metadata_id, start_ts), the natural key of
        a statistics bucket. A row that has since been purged is simply skipped
        — there is nothing left to put back, and that is not a failure.
        """
        state_ts = float(correction["state_ts"])

        cur.execute(
            "UPDATE statistics_short_term SET mean = %s, min = %s, max = %s "
            "WHERE metadata_id = %s AND start_ts = %s",
            (
                correction["orig_sst_mean"],
                correction["orig_sst_min"],
                correction["orig_sst_max"],
                stats_metadata_id,
                bucket_start(state_ts, SHORT_TERM_SECONDS),
            ),
        )
        cur.execute(
            "UPDATE statistics SET mean = %s, min = %s, max = %s "
            "WHERE metadata_id = %s AND start_ts = %s",
            (
                correction["orig_stat_mean"],
                correction["orig_stat_min"],
                correction["orig_stat_max"],
                stats_metadata_id,
                bucket_start(state_ts, HOURLY_SECONDS),
            ),
        )

    def restore_correction(self, correction_id: int, restored_by: str) -> Correction:
        with self._transaction() as cur:
            counters: dict[str, tuple[int, dict[float, str]]] = {}
            self._restore_row(cur, correction_id, restored_by, counters)
            self._rebuild_restored_counters(cur, counters)
        return self.get_correction(correction_id)

    def restore_corrections(self, correction_ids: list[int], restored_by: str) -> BulkRestoreResult:
        counters: dict[str, tuple[int, dict[float, str]]] = {}
        # Each entity's statistics metadata, looked up once however many rows it has.
        known: dict[str, StatisticsMetadata | None] = {}
        entities: set[str] = set()
        skipped: list[str] = []
        restored = 0
        with self._transaction() as cur:
            # Newest first: a measurement correction stored the statistics as
            # it found them, so they are unwound in the reverse order.
            for correction_id in sorted(set(correction_ids), reverse=True):
                try:
                    entities.add(
                        self._restore_row(cur, correction_id, restored_by, counters, known)
                    )
                    restored += 1
                except (NotFound, ConcurrentModification) as exc:
                    # Raised before anything is written for this one.
                    skipped.append(str(exc))
            self._rebuild_restored_counters(cur, counters)
        return BulkRestoreResult(restored, sorted(entities), skipped)

    def _rebuild_restored_counters(
        self, cur: Any, counters: dict[str, tuple[int, dict[float, str]]]
    ) -> None:
        """One cascade per counter, from its earliest restored reading."""
        for entity_id, (metadata_id, times) in counters.items():
            self._recompute_counter_statistics(
                cur,
                entity_id,
                metadata_id,
                min(times),
                also=frozenset(bucket_start(ts, SHORT_TERM_SECONDS) for ts in times),
                old_values=times,
            )

    def _restore_row(
        self,
        cur: Any,
        correction_id: int,
        restored_by: str,
        counters: dict[str, tuple[int, dict[float, str]]],
        known: dict[str, StatisticsMetadata | None] | None = None,
    ) -> str:
        """Restore one correction; returns its entity. Counter totals are left
        for the caller to rebuild."""
        cur.execute(
            "SELECT id, entity_id, state_id, state_ts, orig_state_value, "
            "corrected_value, restored_at, stats_corrected, "
            "orig_sst_mean, orig_sst_min, orig_sst_max, "
            "orig_stat_mean, orig_stat_min, orig_stat_max "
            "FROM state_corrections WHERE id = %s FOR UPDATE",
            (correction_id,),
        )
        correction = cur.fetchone()
        if not correction:
            raise NotFound(f"No correction with id {correction_id}")
        if correction["restored_at"] is not None:
            raise ConcurrentModification("This correction has already been restored.")
        if correction["state_id"] is None:
            raise NotFound(
                "This correction has no states row recorded and cannot be restored automatically."
            )

        cur.execute(
            "SELECT state FROM states WHERE state_id = %s FOR UPDATE",
            (correction["state_id"],),
        )
        current = cur.fetchone()
        if not current:
            raise NotFound(
                "The corrected states row no longer exists — it was most likely "
                "purged by the recorder."
            )
        if current["state"] != correction["corrected_value"]:
            # Someone else changed this row, or a backup was restored over
            # it. Refuse rather than overwrite a value we did not write.
            raise ConcurrentModification(
                f"This row now holds '{current['state']}', not the corrected value "
                f"'{correction['corrected_value']}'. It was changed outside this "
                "add-on, so it will not be overwritten."
            )

        cur.execute(
            "UPDATE states SET state = %s WHERE state_id = %s",
            (correction["orig_state_value"], correction["state_id"]),
        )

        if correction["stats_corrected"]:
            entity = correction["entity_id"]
            if known is None:
                metadata = self.get_statistics_metadata(entity)
            else:
                if entity not in known:
                    known[entity] = self.get_statistics_metadata(entity)
                metadata = known[entity]
            if metadata is not None and metadata.has_sum:
                # A counter cannot be restored from stored values: the
                # correction rewrote every later running total. The chain
                # is rebuilt instead, once all the states it is computed
                # from are back (_rebuild_restored_counters).
                _, times = counters.setdefault(correction["entity_id"], (metadata.id, {}))
                # Newest first: the first value kept for a row is the one the stored
                # totals were built from.
                times.setdefault(float(correction["state_ts"]), correction["corrected_value"])
            elif metadata is not None:
                self._restore_measurement(cur, correction, metadata.id)

        cur.execute(
            "UPDATE state_corrections SET restored_at = UTC_TIMESTAMP(), "
            "restored_by = %s WHERE id = %s",
            (restored_by, correction_id),
        )
        return str(correction["entity_id"])

    def _restore_measurement(self, cur: Any, correction: Any, stats_metadata_id: int) -> None:
        """Put a measurement's statistics back after its state has been restored.

        A correction rebuilds its own 5-minute bucket and the next one, so both
        are rebuilt from the states. Where no other correction has ever reached
        this hour, the values recorded at correction time then go back verbatim.
        Where one has, those values include its effect or lack it, and only the
        states say what is right.
        """
        state_ts = float(correction["state_ts"])
        hour = bucket_start(state_ts, HOURLY_SECONDS)
        cur.execute(
            "SELECT COUNT(*) AS n FROM state_corrections "
            "WHERE entity_id = %s AND id <> %s AND state_ts >= %s AND state_ts < %s",
            (
                correction["entity_id"],
                correction["id"],
                hour - SHORT_TERM_SECONDS,
                hour + HOURLY_SECONDS,
            ),
        )
        alone = cur.fetchone()["n"] == 0
        self._recompute_measurement_statistics(
            cur, correction["entity_id"], stats_metadata_id, state_ts
        )
        if alone:
            self._restore_statistics(cur, correction, stats_metadata_id)

    def find_orphaned_corrections(self) -> list[Correction]:
        # LEFT JOIN so a states row purged by the recorder (not merely
        # reverted by a backup) also counts as orphaned rather than silently
        # disappearing from the check.
        #
        # s.state != c.corrected_value needs the same COLLATE fix as
        # list_entities's correction_count subquery, and for the same
        # reason: state_corrections is this add-on's own table, created with
        # whatever utf8mb4 collation the server defaulted to, which does not
        # necessarily match whatever collation Home Assistant's own recorder
        # schema gave states.state. See the comment there for the full
        # explanation — found against a real installation where the two
        # differed.
        with self._cursor() as cur:
            cur.execute(
                # nosec B608 - _CORRECTION_COLUMNS_QUALIFIED is a module constant
                f"SELECT {_CORRECTION_COLUMNS_QUALIFIED} "  # nosec B608
                "FROM state_corrections c "
                "LEFT JOIN states s ON s.state_id = c.state_id "
                "WHERE c.restored_at IS NULL AND c.dismissed_at IS NULL "
                "AND c.state_id IS NOT NULL "
                "AND (s.state_id IS NULL "
                "OR s.state != c.corrected_value COLLATE utf8mb4_general_ci) "
                "ORDER BY c.created_at DESC, c.id DESC"
            )
            return [self._row_to_correction(r) for r in cur.fetchall()]

    def dismiss_correction(self, correction_id: int, dismissed_by: str) -> Correction:
        with self._transaction() as cur:
            cur.execute(
                "SELECT id, restored_at, dismissed_at FROM state_corrections "
                "WHERE id = %s FOR UPDATE",
                (correction_id,),
            )
            correction = cur.fetchone()
            if not correction:
                raise NotFound(f"No correction with id {correction_id}")
            if correction["restored_at"] is not None:
                raise ConcurrentModification(
                    "This correction has already been restored and cannot be dismissed."
                )
            if correction["dismissed_at"] is not None:
                raise ConcurrentModification("This correction has already been dismissed.")

            cur.execute(
                "UPDATE state_corrections SET dismissed_at = UTC_TIMESTAMP(), "
                "dismissed_by = %s WHERE id = %s",
                (dismissed_by, correction_id),
            )

        return self.get_correction(correction_id)

    # -- bulk correction -------------------------------------------------

    def _bulk_target_rows(
        self, cur: Any, entity_id: str, start_ts: float, end_ts: float
    ) -> list[dict[str, Any]]:
        """Raw state rows in range, oldest first, each flagged if already corrected.

        Ordering matters beyond presentation: apply_bulk_correction applies
        rows chronologically so that, for a counter, each row's cascade
        inherits the correct running total from the row before it — which by
        the time it runs has already been fixed by this same loop.
        """
        cur.execute(
            """
            SELECT s.state_id, s.state, s.last_updated_ts AS ts
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
             WHERE sm.entity_id = %s
               AND s.last_updated_ts >= %s
               AND s.last_updated_ts < %s
             ORDER BY s.last_updated_ts
            """,
            (entity_id, start_ts, end_ts),
        )
        # A reading that is not a number ('unavailable') is left as it is, never filled in.
        rows: list[dict[str, Any]] = [r for r in cur.fetchall() if to_float(r["state"]) is not None]

        try:
            cur.execute(
                "SELECT state_id FROM state_corrections "
                "WHERE entity_id = %s AND restored_at IS NULL "
                "AND state_ts >= %s AND state_ts < %s AND state_id IS NOT NULL",
                (entity_id, start_ts, end_ts),
            )
            already_corrected = {r["state_id"] for r in cur.fetchall()}
        except pymysql.Error as err:
            if not self._is_missing_audit_table(err):
                raise
            already_corrected = set()

        for row in rows:
            row["already_corrected"] = row["state_id"] in already_corrected
        return rows

    def _interpolation_anchors(
        self, cur: Any, entity_id: str, start_ts: float, end_ts: float
    ) -> tuple[Reading | None, Reading | None]:
        """The nearest numeric readings just outside the range, if any.

        Both are needed to interpolate: the reading in effect right before the
        range, and the first real reading once it resumes. Either can be
        missing — the range might start at the very beginning of an entity's
        history, or the entity might never report again.
        """
        cur.execute(
            """
            SELECT s.state, s.last_updated_ts
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
             WHERE sm.entity_id = %s
               AND s.last_updated_ts < %s
               AND s.state NOT IN ('unknown', 'unavailable')
             ORDER BY s.last_updated_ts DESC
             LIMIT 1
            """,
            (entity_id, start_ts),
        )
        before_row = cur.fetchone()

        cur.execute(
            """
            SELECT s.state, s.last_updated_ts
              FROM states s
              JOIN states_meta sm ON sm.metadata_id = s.metadata_id
             WHERE sm.entity_id = %s
               AND s.last_updated_ts >= %s
               AND s.state NOT IN ('unknown', 'unavailable')
             ORDER BY s.last_updated_ts
             LIMIT 1
            """,
            (entity_id, end_ts),
        )
        after_row = cur.fetchone()

        before = None
        if before_row is not None:
            value = to_float(before_row["state"])
            if value is not None:
                before = Reading(value=value, ts=float(before_row["last_updated_ts"]))

        after = None
        if after_row is not None:
            value = to_float(after_row["state"])
            if value is not None:
                after = Reading(value=value, ts=float(after_row["last_updated_ts"]))

        return before, after

    def bulk_correction_preview(
        self, entity_id: str, start_ts: float, end_ts: float
    ) -> BulkPreview:
        with self._cursor() as cur:
            rows = self._bulk_target_rows(cur, entity_id, start_ts, end_ts)
            before, after = self._interpolation_anchors(cur, entity_id, start_ts, end_ts)

        already_corrected = sum(1 for r in rows if r["already_corrected"])
        return BulkPreview(
            total=len(rows),
            correctable=len(rows) - already_corrected,
            already_corrected=already_corrected,
            can_interpolate=before is not None and after is not None,
        )

    def _cascade_bulk(
        self,
        cur: Any,
        entity_id: str,
        stats_metadata_id: int,
        corrections: list[tuple[int, float]],
    ) -> None:
        """One counter cascade covering every correction of a bulk edit.

        `corrections` holds (audit id, reading time), oldest first. Each audit
        row gets the statistics as they stood before the edit; the size of the
        cascade is recorded once, on the first.
        """
        first_ts, last_ts = corrections[0][1], corrections[-1][1]

        def before(width: float, short_term: bool) -> dict[float, StatisticsRow]:
            rows = self._statistics_with(
                cur,
                stats_metadata_id,
                bucket_start(first_ts, width),
                bucket_start(last_ts, width) + width,
                short_term=short_term,
            )
            return {row.start_ts: row for row in rows}

        short_term = before(SHORT_TERM_SECONDS, True)
        hourly = before(HOURLY_SECONDS, False)
        old_values: dict[float, str] = {}
        for correction_id, ts in corrections:
            cur.execute(
                "SELECT orig_state_value FROM state_corrections WHERE id = %s",
                (correction_id,),
            )
            old_values[ts] = cur.fetchone()["orig_state_value"]
        _, _, cascade_rows, delta = self._recompute_counter_statistics(
            cur,
            entity_id,
            stats_metadata_id,
            first_ts,
            also=frozenset(bucket_start(ts, SHORT_TERM_SECONDS) for _, ts in corrections),
            old_values=old_values,
        )

        audit: list[tuple[Any, ...]] = []
        for index, (correction_id, ts) in enumerate(corrections):
            short = short_term.get(bucket_start(ts, SHORT_TERM_SECONDS))
            hour = hourly.get(bucket_start(ts, HOURLY_SECONDS))
            audit.append(
                (
                    short.state if short else None,
                    short.sum if short else None,
                    hour.state if hour else None,
                    hour.sum if hour else None,
                    delta if index == 0 else None,
                    cascade_rows if index == 0 else None,
                    correction_id,
                )
            )
        cur.executemany(
            "UPDATE state_corrections SET orig_sst_state = %s, orig_sst_sum = %s, "
            "orig_stat_state = %s, orig_stat_sum = %s, sum_delta_applied = %s, "
            "cascade_rows_updated = %s, stats_corrected = 1 WHERE id = %s",
            audit,
        )

    def apply_bulk_correction(
        self,
        *,
        entity_id: str,
        start_ts: float,
        end_ts: float,
        strategy: str,
        value: str | None,
        quality: Quality,
        note: str | None,
        created_by: str,
    ) -> BulkCorrectionResult:
        sensor_type = self.get_entity(entity_id).sensor_type
        stats_metadata = self.get_statistics_metadata(entity_id)
        sensor_type = effective_sensor_type(sensor_type, stats_metadata)

        with self._transaction() as cur:
            # One bulk correction per entity at a time. Without this, two requests
            # for the same range both read the rows as uncorrected, and the second
            # then writes a second audit row for each once the first has committed.
            # The lock lasts until this connection closes, and is taken before the
            # transaction's first read so that the rows are read after it.
            cur.execute(
                "SELECT GET_LOCK(%s, %s) AS locked",
                (
                    "hr_bulk_" + hashlib.md5(entity_id.encode(), usedforsecurity=False).hexdigest(),
                    self._config.lock_wait_timeout,
                ),
            )
            if cur.fetchone()["locked"] != 1:
                raise LockTimeout("Another bulk correction of this sensor is running. Try again.")
            rows = self._bulk_target_rows(cur, entity_id, start_ts, end_ts)
            targets = [r for r in rows if not r["already_corrected"]]

            if len(targets) > MAX_BULK_ROWS:
                raise InvalidRange(
                    f"This range holds {len(targets)} correctable rows, more than the "
                    f"{MAX_BULK_ROWS}-row limit for a single bulk correction. Choose a "
                    "narrower range."
                )

            # Resolved once, up front, into a single value_for(ts) function —
            # rather than branching on `strategy` inside the loop with an
            # assert to narrow the type. Asserts are stripped under python -O,
            # which would leave a wrong branch silently reachable in exactly
            # the build that ships.
            if strategy == "interpolate":
                before, after = self._interpolation_anchors(cur, entity_id, start_ts, end_ts)
                if before is None or after is None:
                    raise InvalidRange(
                        "Cannot interpolate: this range needs a numeric reading on both "
                        "sides of it, and at least one side has none."
                    )
                anchor_before, anchor_after = before, after

                def value_for(ts: float) -> str:
                    span = anchor_after.ts - anchor_before.ts
                    fraction = (ts - anchor_before.ts) / span if span else 0.0
                    interpolated = (
                        anchor_before.value + (anchor_after.value - anchor_before.value) * fraction
                    )
                    return repr(interpolated)
            elif value is not None:
                constant_value = value

                def value_for(ts: float) -> str:
                    return constant_value
            else:
                raise InvalidRange("A value is required for a constant bulk correction.")

            correction_ids: list[int] = []
            for row in targets:
                row_value = value_for(float(row["ts"]))
                correction_ids.append(
                    self._apply_one_correction(
                        cur,
                        entity_id=entity_id,
                        sensor_type=sensor_type,
                        stats_metadata=stats_metadata,
                        state_id=row["state_id"],
                        # What was read above: a reading changed since (a single correction
                        # that committed while this waited for the row) is refused, not
                        # corrected a second time.
                        expected_original=row["state"],
                        new_value=row_value,
                        quality=quality,
                        note=note,
                        created_by=created_by,
                        # A counter's totals are rebuilt once, below: doing it
                        # per row rewrites every later row that many times.
                        cascade_counter=False,
                    )
                )

            if targets and stats_metadata is not None and sensor_type is SensorType.COUNTER:
                self._cascade_bulk(
                    cur,
                    entity_id,
                    stats_metadata.id,
                    [(cid, float(r["ts"])) for cid, r in zip(correction_ids, targets, strict=True)],
                )

        return BulkCorrectionResult(
            entity_id=entity_id,
            correction_ids=correction_ids,
            applied=len(correction_ids),
            skipped=len(rows) - len(targets),
        )
