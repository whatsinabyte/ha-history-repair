"""Flask application: Ingress plumbing, pages, and the JSON API."""

from __future__ import annotations

import contextlib
import csv
import io
import itertools
import logging
import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from flask import Flask, jsonify, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

import hr_corrections
from hr_adjustments import Adjustment, AdjustmentLog, start_of_jump
from hr_chain import Hour, advise, chain_of
from hr_config import AppConfig
from hr_corrections import CORRECTABLE_SENSOR_TYPES, ValidationError
from hr_db import (
    ENTITY_SORT_DIRECTIONS,
    ENTITY_SORT_KEYS,
    AdapterError,
    ConcurrentModification,
    ConnectionFailed,
    DatabaseAdapter,
    InvalidRange,
    LockTimeout,
    NotFound,
)
from hr_dismissals import AcceptedLevels
from hr_ha_api import HomeAssistantApiError, HomeAssistantClient, client_from_env
from hr_mariadb import MariaDBAdapter
from hr_models import Entity, SensorType
from hr_outliers import (
    DEFAULT_THRESHOLD,
    Problem,
    detect_counter_outliers,
    detect_measurement_outliers,
    rank_problems,
    rank_suspects,
    scan_hourly,
)
from hr_postgres import PostgresAdapter
from hr_sqlite import SQLiteAdapter
from hr_state import AddonState
from hr_statistics import HOURLY_SECONDS, Reading, backfill_from_statistics

_LOGGER = logging.getLogger(__name__)

_HA_REFUSED = "Home Assistant did not accept the change. The add-on log has the details."

DEFAULT_RANGE_SECONDS = 24 * 3600
MAX_PAGE_SIZE = 500
DEFAULT_SCAN_DAYS = 30
MAX_SCAN_DAYS = 365
MAX_PROBLEMS = 20
SCAN_CACHE_SECONDS = 600
# Enough to work through; beyond this the list stops being a shortlist.
# How many suspects a request may ask for, and how many it gets when it does not say.
MAX_SUSPECTS = 100
DEFAULT_SUSPECTS = 10


class IngressMiddleware:
    """Honour the base path Supervisor's Ingress proxy serves the add-on under.

    Without this, every URL Flask generates would be absolute from the domain
    root and would miss the /api/hassio_ingress/<token>/ prefix.
    """

    def __init__(self, wsgi_app: Callable[..., Any]) -> None:
        self._app = wsgi_app

    def __call__(self, environ: dict[str, Any], start_response: Any) -> Iterable[bytes]:
        ingress_path = environ.get("HTTP_X_INGRESS_PATH")
        # Only Supervisor sets this, and always to an absolute path on this host.
        # Anything else ("//other.example", "http://...") would turn the redirects
        # the app builds into links to another site.
        if ingress_path and (not ingress_path.startswith("/") or ingress_path.startswith("//")):
            ingress_path = None
        if ingress_path:
            environ["SCRIPT_NAME"] = ingress_path
            path = environ.get("PATH_INFO", "")
            if path.startswith(ingress_path):
                environ["PATH_INFO"] = path[len(ingress_path) :] or "/"
        result: Iterable[bytes] = self._app(environ, start_response)
        return result


def serialise(value: Any) -> Any:
    """Turn dataclasses and enums into something jsonify can handle."""
    if is_dataclass(value) and not isinstance(value, type):
        return {k: serialise(v) for k, v in asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (list, tuple)):
        return [serialise(v) for v in value]
    if isinstance(value, dict):
        return {k: serialise(v) for k, v in value.items()}
    return value


def _csv_timestamp(value: str | float | None) -> str:
    """One consistent, human-readable timestamp for every CSV column.

    Before this, the exported audit trail mixed three shapes on the same
    row: `state_ts` as a raw epoch float (no date at all — "1756472313.7"),
    and `created_at`/`restored_at`/`dismissed_at` as ISO strings with
    microseconds ("2026-08-29T13:06:09.453177"). Neither matches the
    friendly on-screen date the UI shows for the same correction, and the
    epoch column has no date a person can read at a glance. `state_ts` is a
    float epoch (see hr_models.py); the other three are already ISO strings
    from `.isoformat()`. Not locale- or time_format-dependent, unlike the
    on-screen display: a CSV may be opened by anyone, so an unambiguous
    "YYYY-MM-DD HH:MM:SS" that also sorts correctly as plain text is safer
    here than reproducing the viewer's own 12/24-hour preference.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        dt = datetime.fromtimestamp(value, tz=UTC)
    else:
        dt = datetime.fromisoformat(value)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# Enough for a month of a sensor reporting every half minute.
MAX_GRAPH_READINGS = 100_000
# How far before the graph to look for the total the first hour follows.
TOTALS_LOOKBACK_SECONDS = 30 * 86400
# How long to wait for Home Assistant's queued change to a total to appear.
ADJUST_WAIT_ATTEMPTS = 20
ADJUST_WAIT_SECONDS = 0.25
# As many as the corrections page lists.
MAX_RESTORE = 500


class ScanBusy(Exception):
    """The first scan is still running and enough requests are already waiting for it."""


# Requests that may queue behind a scan. The server runs four threads, and a scan of a
# large database takes a while; if every thread waited, nothing else (the page assets,
# Supervisor's health check) could be answered and the watchdog would restart the add-on
# in the middle of the scan.
MAX_REQUESTS_WAITING_FOR_A_SCAN = 2


class ScanCache:
    """Remembers the problem scan, which reads every sensor's statistics.

    Every page shows its result, so without this each step between screens
    waited for the scan again. A correction changes one sensor, so only that
    one is looked at again, on the next request for the list. A result that has
    grown old is still handed out while a new one is made behind it: only the
    very first request has to wait.
    """

    def __init__(self, scan: Callable[[int, str | None], list[Problem]], seconds: float) -> None:
        self._scan = scan
        self._seconds = seconds
        self._lock = threading.Lock()
        self._waiting = 0
        self._waiting_lock = threading.Lock()
        # days -> (when scanned, what was found, entities changed since)
        self._results: dict[int, tuple[float, list[Problem], set[str]]] = {}
        # days -> entities changed while its replacement is being made
        self._refreshing: dict[int, set[str]] = {}

    def get(self, days: int) -> list[Problem]:
        # Held while scanning, so requests arriving together share one scan, but only a
        # few may wait for it; the others are told to come back.
        if not self._lock.acquire(blocking=False):
            with self._waiting_lock:
                if self._waiting >= MAX_REQUESTS_WAITING_FOR_A_SCAN:
                    raise ScanBusy("The sensors are being scanned. Try again in a minute.")
                self._waiting += 1
            try:
                self._lock.acquire()
            finally:
                with self._waiting_lock:
                    self._waiting -= 1
        try:
            return self._get_locked(days)
        finally:
            self._lock.release()

    def _get_locked(self, days: int) -> list[Problem]:
        cached = self._results.get(days)
        if cached is None:
            cached = (time.monotonic(), self._scan(days, None), set())
        elif time.monotonic() - cached[0] >= self._seconds and days not in self._refreshing:
            self._refreshing[days] = set()
            threading.Thread(target=self._refresh, args=(days,), daemon=True).start()
        scanned_at, found, changed = cached
        for entity_id in changed:
            others = [p for p in found if p.entity_id != entity_id]
            found = rank_problems(others + self._scan(days, entity_id))
        self._results[days] = (scanned_at, found, set())
        return found

    def _refresh(self, days: int) -> None:
        try:
            found = self._scan(days, None)
        except Exception:
            _LOGGER.exception("Problem scan failed; keeping the previous result")
            with self._lock:
                del self._refreshing[days]
            return
        with self._lock:
            # What was corrected meanwhile may have been read before it was.
            self._results[days] = (time.monotonic(), found, self._refreshing.pop(days))

    def changed(self, entity_id: str) -> None:
        # Waits for a first scan in progress, which may have read the old values.
        with self._lock:
            for _, _, entities in self._results.values():
                entities.add(entity_id)
            for entities in self._refreshing.values():
                entities.add(entity_id)


MAX_USER_NAME_LENGTH = 255
_DATABASE_REFUSED = (
    "The database could not be reached or did not accept the request. "
    "The add-on log has the details."
)


def current_user() -> str:
    """The Home Assistant user behind the Ingress request.

    Supervisor sets these headers for authenticated Ingress traffic; the
    fallback covers direct access during development.
    """
    name = (
        request.headers.get("X-Remote-User-Display-Name")
        or request.headers.get("X-Remote-User-Name")
        or "unknown"
    )
    # created_by is a 255-character column; a longer name would make the audit
    # insert fail on MariaDB and PostgreSQL.
    return name[:MAX_USER_NAME_LENGTH]


def json_object() -> dict[str, Any]:
    """The request's JSON body, which must be an object (an empty body is {})."""
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ValidationError("The request body must be a JSON object.")
    return body


def text_field(body: dict[str, Any], field: str) -> str:
    """A required string field."""
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise ValidationError(f"Missing required field: {field}")
    return value


def number_field(value: Any, field: str) -> float:
    """A finite number, from a JSON number or a numeric string."""
    if isinstance(value, bool):
        raise ValidationError(f"{field} must be a number.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be a number.") from None
    if not math.isfinite(number):
        raise ValidationError(f"{field} must be a finite number.")
    return number


def query_number(name: str, default: float | None = None) -> float | None:
    """A finite number from the query string, or the default when it is absent."""
    value = request.args.get(name, type=float)
    if value is None:
        return default
    if not math.isfinite(value):
        raise ValidationError(f"{name} must be a finite number.")
    return value


def scan_days(body: dict[str, Any]) -> int:
    """The number of days to scan, from a request body, kept within the limits."""
    raw = body.get("days") or DEFAULT_SCAN_DAYS
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValidationError("days must be a whole number.")
    try:
        days = int(raw)
    except (ValueError, OverflowError):
        raise ValidationError("days must be a whole number.") from None
    return min(max(days, 1), MAX_SCAN_DAYS)


def csv_text(value: Any) -> Any:
    """A text cell that a spreadsheet would read as a formula is made plain text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def build_adapter(config: AppConfig) -> DatabaseAdapter:
    """The concrete adapter for whichever recorder database this add-on faces.

    These are the three backends Home Assistant's recorder itself supports.
    SQLite is its default; MariaDB is what most of this project was built and
    verified against first; PostgreSQL is the third. All satisfy the same
    DatabaseAdapter contract, so nothing above this line needs to know which
    one is running.
    """
    if config.db_type == "sqlite":
        if config.sqlite is None:
            raise ValueError("db_type is 'sqlite' but no sqlite configuration was provided.")
        return SQLiteAdapter(config.sqlite)
    if config.database is None:
        raise ValueError(
            f"db_type is '{config.db_type}' but no database configuration was provided."
        )
    if config.db_type == "postgres":
        return PostgresAdapter(config.database)
    return MariaDBAdapter(config.database)


def create_app(
    config: AppConfig | None = None,
    adapter: DatabaseAdapter | None = None,
    ha_client: HomeAssistantClient | None = None,
) -> Flask:
    """Build the Flask app. Tests inject a fake adapter instead of a real one."""
    config = config or AppConfig.from_env()

    app = Flask(__name__)
    app.wsgi_app = IngressMiddleware(app.wsgi_app)  # type: ignore[method-assign]
    app.config["HR_CONFIG"] = config

    db: DatabaseAdapter = adapter or build_adapter(config)
    # Absent outside an add-on, and absent when API access was not granted.
    # Its absence costs a restart after a correction, never correctness.
    home_assistant = ha_client if ha_client is not None else client_from_env()
    state = AddonState(config.state_dir)
    adjustments = AdjustmentLog(config.state_dir)
    accepted = AcceptedLevels(config.state_dir)
    adjusting = threading.Lock()
    app.extensions["hr_db"] = db
    app.extensions["hr_state"] = state

    @app.context_processor
    def _inject_time_format() -> dict[str, str]:
        return {"time_format": config.time_format}

    # A form posted from another site arrives with one of these content types, which
    # a page cannot send with fetch() and a JSON body. Every request this app's own
    # pages make is JSON or has no body, so the others are refused.
    _FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain")

    @app.before_request
    def _refuse_cross_site_posts() -> None:
        if request.method not in ("POST", "DELETE", "PUT", "PATCH"):
            return
        # A request another site makes through the reader's browser: a form, or a
        # fetch() with no content type, which needs no preflight. The browser says so.
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ValidationError("This request came from another site.")
        if request.mimetype in _FORM_TYPES:
            raise ValidationError("Requests must be sent as JSON.")

    # -- error handling ----------------------------------------------------

    @app.errorhandler(ValidationError)
    def _on_validation_error(err: ValidationError) -> tuple[Response, int]:
        return jsonify(error=str(err), kind="validation"), 400

    @app.errorhandler(ConcurrentModification)
    def _on_conflict(err: ConcurrentModification) -> tuple[Response, int]:
        return jsonify(error=str(err), kind="conflict"), 409

    @app.errorhandler(LockTimeout)
    def _on_lock_timeout(err: LockTimeout) -> tuple[Response, int]:
        return jsonify(error=str(err), kind="lock_timeout"), 503

    @app.errorhandler(ScanBusy)
    def _on_scan_busy(err: ScanBusy) -> tuple[Response, int]:
        response = jsonify(error=str(err), kind="scanning")
        response.headers["Retry-After"] = "30"
        return response, 503

    @app.errorhandler(NotFound)
    def _on_not_found(err: NotFound) -> tuple[Response, int]:
        return jsonify(error=str(err), kind="not_found"), 404

    @app.errorhandler(InvalidRange)
    def _on_invalid_range(err: InvalidRange) -> tuple[Response, int]:
        return jsonify(error=str(err), kind="invalid_range"), 400

    @app.errorhandler(ConnectionFailed)
    def _on_connection_failed(err: ConnectionFailed) -> tuple[Response, int]:
        # The driver's own text can name the host and user, so it goes to the log.
        _LOGGER.warning("Database request failed: %s", err)
        return jsonify(error=_DATABASE_REFUSED, kind="connection"), 503

    @app.errorhandler(AdapterError)
    def _on_adapter_error(err: AdapterError) -> tuple[Response, int]:
        _LOGGER.exception("Adapter error")
        return jsonify(error=_DATABASE_REFUSED, kind="database"), 500

    # -- pages -------------------------------------------------------------

    @app.route("/")
    def index() -> Any:
        if not state.onboarding_complete:
            return redirect(url_for("onboarding"))
        return render_template("entities.html", active="entities")

    @app.route("/onboarding")
    def onboarding() -> Any:
        return render_template("onboarding.html", active="onboarding", state=state.as_dict())

    @app.route("/entity/<path:entity_id>")
    def entity_page(entity_id: str) -> Any:
        if not state.onboarding_complete:
            return redirect(url_for("onboarding"))
        entity = db.get_entity(entity_id)
        return render_template(
            "entity.html",
            # Not "entities": a highlighted tab reads as "you are here", and
            # this one has to read as the way back.
            active="entity",
            entity=serialise(entity),
            correctable=entity.sensor_type in CORRECTABLE_SENSOR_TYPES,
            is_counter=entity.sensor_type is SensorType.COUNTER,
            # Shown inside the overview, which supplies the chrome around it.
            embed=request.args.get("embed") == "1",
        )

    @app.route("/audit")
    def audit_page() -> Any:
        if not state.onboarding_complete:
            return redirect(url_for("onboarding"))
        return render_template("audit.html", active="audit")

    # -- API ---------------------------------------------------------------

    def scan(days: int, entity_id: str | None) -> list[Problem]:
        since = time.time() - days * 86400
        started = time.monotonic()
        rows = db.fetch_hourly_extremes(since, entity_id)
        read = time.monotonic()
        traits = db.fetch_sensor_traits(entity_id)
        described_at = time.monotonic()
        found = scan_hourly(rows, traits)
        if entity_id is None:
            _LOGGER.info(
                "Problem scan of %d days took %.1fs: statistics %.1fs (%d rows), "
                "sensor details %.1fs, judging %.1fs",
                days,
                time.monotonic() - started,
                read - started,
                len(rows),
                described_at - read,
                time.monotonic() - described_at,
            )
        return found

    scans = ScanCache(scan, SCAN_CACHE_SECONDS)

    def warm_scan() -> None:
        """Make the first screen's scan before anyone asks for it."""
        if not state.onboarding_complete:
            return
        try:
            # Looking the entries up takes a few seconds too; `described` keeps them.
            described(scans.get(DEFAULT_SCAN_DAYS))
        except Exception:
            _LOGGER.exception("Problem scan at start-up failed")

    app.extensions["warm_scan"] = warm_scan

    # Looking each listed entity up again took seconds on a small machine, long
    # after the scan itself was cached. A rescan makes new Problem objects, so
    # comparing those is enough to know when a description is out of date.
    descriptions: dict[tuple[str, float], tuple[Problem, dict[str, Any] | None]] = {}

    def describe(problem: Problem, looked_up: dict[str, Entity | None]) -> dict[str, Any] | None:
        key = (problem.entity_id, problem.ts)
        known = descriptions.get(key)
        if known and known[0] is problem:
            return known[1]
        if problem.entity_id not in looked_up:
            looked_up[problem.entity_id] = None
            # Statistics outlive an entity that has since been removed.
            with contextlib.suppress(NotFound):
                looked_up[problem.entity_id] = db.get_entity(problem.entity_id)
        entity = looked_up[problem.entity_id]
        entry: dict[str, Any] | None = None
        if entity:
            entry = serialise(problem) | {
                "friendly_name": entity.friendly_name,
                "unit": entity.unit,
                "is_counter": entity.sensor_type is SensorType.COUNTER,
            }
        descriptions[key] = (problem, entry)
        return entry

    describing = threading.Lock()

    def described(found: list[Problem]) -> list[dict[str, Any]]:
        # One at a time: a request arriving while the start-up scan describes
        # its result then finds the entries ready instead of looking them up too.
        with describing:
            looked_up: dict[str, Entity | None] = {}
            entries = (describe(problem, looked_up) for problem in found)
            return list(itertools.islice(filter(None, entries), MAX_PROBLEMS))

    @app.get("/api/problems")
    def api_problems() -> Response:
        days = request.args.get("days", default=DEFAULT_SCAN_DAYS, type=int)
        days = min(max(days, 1), MAX_SCAN_DAYS)
        levels = accepted.entries()
        shown = [
            p
            for p in scans.get(days)
            if not (p.entity_id in levels and levels[p.entity_id].covers(p.value))
        ]
        return jsonify(problems=described(shown), days=days, accepted=len(levels))

    @app.post("/api/accepted-levels")
    def api_accept_level() -> tuple[Response, int]:
        """ "Not a problem": take this problem's level as ordinary for its sensor."""
        body = json_object()
        days = scan_days(body)
        found = next(
            (
                p
                for p in scans.get(days)
                if p.entity_id == body.get("entity_id") and p.ts == body.get("ts")
            ),
            None,
        )
        if found is None:
            raise NotFound("That problem is no longer listed.")
        level = accepted.accept(found.entity_id, found.value, time.time(), current_user())
        return jsonify(level=serialise(level)), 201

    @app.get("/api/accepted-levels")
    def api_list_accepted_levels() -> Response:
        return jsonify(levels=serialise(list(accepted.entries().values())))

    @app.delete("/api/accepted-levels/<path:entity_id>")
    def api_reset_accepted_level(entity_id: str) -> Response:
        accepted.reset(entity_id)
        return jsonify(ok=True)

    @app.get("/api/health")
    def api_health() -> Response:
        report = db.check_health()
        payload = serialise(report)
        payload["ok"] = report.ok
        payload["onboarding_complete"] = state.onboarding_complete
        return jsonify(payload)

    @app.post("/api/onboarding")
    def api_onboarding() -> Any:
        body = json_object()
        if not body.get("backup_acknowledged"):
            raise ValidationError("Please confirm that you have a backup before continuing.")
        report = db.check_health()
        if not report.ok:
            return (
                jsonify(
                    error="The database checks did not pass.",
                    kind="health",
                    health=serialise(report),
                ),
                400,
            )
        db.ensure_audit_table()
        state.update(
            onboarding_complete=True,
            backup_acknowledged_at=time.time(),
            backup_acknowledged_by=current_user(),
        )
        return jsonify(ok=True)

    @app.get("/api/entities")
    def api_entities() -> Response:
        search = request.args.get("search") or None
        limit = min(max(request.args.get("limit", default=100, type=int), 1), MAX_PAGE_SIZE)
        offset = max(request.args.get("offset", default=0, type=int), 0)

        # A display ordering and a browse filter, not correctness-critical
        # input — an unrecognised value falls back to the default rather than
        # failing the request.
        sensor_type: SensorType | None = None
        raw_type = request.args.get("type")
        if raw_type:
            try:
                sensor_type = SensorType(raw_type)
            except ValueError:
                sensor_type = None
        sort = request.args.get("sort", "entity_id")
        if sort not in ENTITY_SORT_KEYS:
            sort = "entity_id"
        sort_dir = request.args.get("dir", "asc")
        if sort_dir not in ENTITY_SORT_DIRECTIONS:
            sort_dir = "asc"

        entities = db.list_entities(
            search=search,
            sensor_type=sensor_type,
            sort=sort,
            sort_dir=sort_dir,
            limit=limit,
            offset=offset,
        )
        return jsonify(
            entities=serialise(entities),
            total=db.count_entities(search=search, sensor_type=sensor_type),
            limit=limit,
            offset=offset,
            sort=sort,
            dir=sort_dir,
        )

    @app.get("/api/entities/<path:entity_id>/states")
    def api_states(entity_id: str) -> Response:
        end_ts = query_number("end", time.time()) or 0.0
        start_ts = query_number("start", end_ts - DEFAULT_RANGE_SECONDS) or 0.0
        if start_ts >= end_ts:
            raise ValidationError("The start of the range must come before its end.")
        threshold = query_number("threshold", DEFAULT_THRESHOLD)
        if threshold is None:
            threshold = DEFAULT_THRESHOLD
        wanted = query_number("suspects", DEFAULT_SUSPECTS)
        suspect_limit = (
            DEFAULT_SUSPECTS if wanted is None else int(min(max(wanted, 1), MAX_SUSPECTS))
        )

        entity = db.get_entity(entity_id)
        series = db.fetch_states(entity_id, start_ts, end_ts, limit=MAX_GRAPH_READINGS, newest=True)
        points = series.points

        # The requested range reaches further back than raw states survive
        # (the recorder purges them; long-term statistics never are — see
        # docs/long-term-statistics-graph-design.md). Backfilled points are never
        # candidates for outlier detection below: there is nothing to correct
        # on an hourly average whose source row is already gone, so flagging
        # one would invite a click that goes nowhere.
        earliest_raw_ts = points[0].ts if points else end_ts
        # A cut-off range starts late because of the limit, not the recorder.
        if earliest_raw_ts > start_ts and not series.truncated:
            metadata = db.get_statistics_metadata(entity_id)
            if metadata is not None:
                statistics_rows = db.fetch_statistics(metadata.id, start_ts, earliest_raw_ts)
                points = backfill_from_statistics(
                    points, statistics_rows, is_counter=entity.sensor_type is SensorType.COUNTER
                )

        readings = [
            Reading(value=p.numeric_value, ts=p.ts)
            for p in points
            if p.numeric_value is not None and p.source == "state"
        ]
        if entity.sensor_type is SensorType.COUNTER:
            candidates = detect_counter_outliers(readings, threshold=threshold)
        elif entity.sensor_type is SensorType.MEASUREMENT:
            candidates = detect_measurement_outliers(readings, threshold=threshold)
        else:
            candidates = []
        candidate_ts = {c.ts for c in candidates}
        # An already corrected reading has been dealt with.
        corrected_ts = {p.ts for p in points if p.correction_id}
        suspects = [s for s in rank_suspects(readings, candidates) if s.ts not in corrected_ts]

        # Not serialise(): copying 100,000 dataclasses that way takes seconds.
        serialised_points = [{**vars(p), "is_candidate": p.ts in candidate_ts} for p in points]

        return jsonify(
            entity=serialise(entity),
            start=start_ts,
            end=end_ts,
            points=serialised_points,
            suspects=serialise(suspects[:suspect_limit]),
            # How many there were before the list was cut to what was asked for.
            suspect_total=len(suspects),
            suspect_limit=suspect_limit,
            # The browser needs to know it is looking at part of the range, so
            # an absent outlier cannot be mistaken for a clean sensor.
            truncated=series.truncated,
            limit=series.limit,
            threshold=threshold,
        )

    @app.get("/api/entities/<path:entity_id>/totals")
    def api_totals(entity_id: str) -> Response:
        """A counter's change per hour, from the running total in its statistics.

        The problem scan judges these, and the readings graph cannot show them:
        a total can jump where every reading is right.
        """
        end_ts = query_number("end", time.time()) or 0.0
        start_ts = query_number("start", end_ts - DEFAULT_RANGE_SECONDS) or 0.0
        metadata = db.get_statistics_metadata(entity_id)
        if metadata is None or not metadata.has_sum:
            return jsonify(changes=[], unit=None)
        # From further back, so the first hour shown has one to be compared with.
        rows = db.fetch_statistics(metadata.id, start_ts - TOTALS_LOOKBACK_SECONDS, end_ts)
        totals = [(r.start_ts, float(r.sum)) for r in rows if r.sum is not None]
        changes = [
            {"ts": ts, "change": total - previous}
            for (_, previous), (ts, total) in itertools.pairwise(totals)
            if ts >= start_ts
        ]
        return jsonify(changes=changes, unit=metadata.unit_of_measurement)

    def hour_change(metadata_id: int, hour_ts: float) -> float:
        """How much the running total moved in the hour starting at `hour_ts`."""
        rows = db.fetch_statistics(
            metadata_id, hour_ts - TOTALS_LOOKBACK_SECONDS, hour_ts + HOURLY_SECONDS
        )
        totals = [(r.start_ts, float(r.sum)) for r in rows if r.sum is not None]
        if len(totals) < 2 or totals[-1][0] != hour_ts:
            raise NotFound("The statistics have no total to change for that hour.")
        return totals[-1][1] - totals[-2][1]

    def shown(metadata_id: int, hour_ts: float, expected: float) -> bool:
        """Wait a little for Home Assistant's queued change to appear."""
        for attempt in range(ADJUST_WAIT_ATTEMPTS):
            if attempt:
                time.sleep(ADJUST_WAIT_SECONDS)
            if math.isclose(hour_change(metadata_id, hour_ts), expected, abs_tol=0.001):
                return True
        return False

    def require_home_assistant() -> HomeAssistantClient:
        if home_assistant is None:
            raise ValidationError(
                "Changing a total needs Home Assistant's API, which this app cannot reach."
            )
        return home_assistant

    @app.post("/api/entities/<path:entity_id>/adjust-total")
    def api_adjust_total(entity_id: str) -> tuple[Response, int]:
        if not state.onboarding_complete:
            raise ValidationError("Please complete onboarding first.")
        body = json_object()
        client = require_home_assistant()
        metadata = db.get_statistics_metadata(entity_id)
        if metadata is None or not metadata.has_sum:
            raise ValidationError("This sensor has no running total.")
        try:
            hour_ts = number_field(body["ts"], "ts")
            expected = number_field(body["expected_change"], "expected_change")
        except KeyError as err:
            raise ValidationError("ts and expected_change are required.") from err
        new_change = float(hr_corrections.validate_new_value(body.get("new_change")))
        if body.get("acknowledged") is not True:
            raise ValidationError("Confirm that every later total moves with this one.")

        # One at a time, so that a double click cannot shift the totals twice.
        with adjusting:
            old_change = hour_change(metadata.id, hour_ts)
            if not math.isclose(old_change, expected, abs_tol=0.001):
                raise ConcurrentModification(
                    "This hour changed since the page was loaded. Reload and check it again."
                )
            amount = new_change - old_change
            if math.isclose(amount, 0, abs_tol=0.001):
                raise ValidationError("That is what the hour already says.")
            short_term = db.fetch_statistics(
                metadata.id,
                hour_ts - HOURLY_SECONDS,
                hour_ts + HOURLY_SECONDS,
                short_term=True,
            )
            entry = adjustments.add(
                Adjustment(
                    id=0,
                    entity_id=entity_id,
                    hour_ts=hour_ts,
                    start_ts=start_of_jump(short_term, hour_ts, amount),
                    old_change=old_change,
                    new_change=new_change,
                    unit=metadata.unit_of_measurement,
                    created_at=time.time(),
                    created_by=current_user(),
                )
            )
            try:
                client.adjust_sum_statistics(
                    statistic_id=entity_id,
                    start_ts=entry.start_ts,
                    adjustment=amount,
                    unit=metadata.unit_of_measurement,
                )
            except HomeAssistantApiError as err:
                # A lost reply does not mean nothing happened: look first.
                if not shown(metadata.id, hour_ts, new_change):
                    adjustments.remove(entry.id)
                    _LOGGER.warning("Home Assistant refused the adjustment: %s", err)
                    return jsonify(error=_HA_REFUSED, kind="home_assistant"), 503
            applied = shown(metadata.id, hour_ts, new_change)
            scans.changed(entity_id)
        return jsonify(adjustment=serialise(entry), applied=applied), 201

    @app.get("/api/adjustments")
    def api_list_adjustments() -> Response:
        return jsonify(adjustments=serialise(list(reversed(adjustments.entries()))))

    @app.post("/api/adjustments/<int:adjustment_id>/undo")
    def api_undo_adjustment(adjustment_id: int) -> tuple[Response, int]:
        client = require_home_assistant()
        with adjusting:
            entry = next((e for e in adjustments.entries() if e.id == adjustment_id), None)
            if entry is None:
                raise NotFound("No such adjustment.")
            if entry.undone_at is not None:
                raise ConcurrentModification("This adjustment has already been undone.")
            try:
                client.adjust_sum_statistics(
                    statistic_id=entry.entity_id,
                    start_ts=entry.start_ts,
                    adjustment=-entry.amount,
                    unit=entry.unit,
                )
            except HomeAssistantApiError as err:
                _LOGGER.warning("Home Assistant refused the undo: %s", err)
                return jsonify(error=_HA_REFUSED, kind="home_assistant"), 503
            adjustments.mark_undone(entry.id, time.time())
            scans.changed(entry.entity_id)
        return jsonify(ok=True), 200

    @app.get("/api/entities/<path:entity_id>/chain")
    def api_chain(entity_id: str) -> Response:
        """The sensors this one is connected to, and what each did that hour."""
        hour_ts = request.args.get("ts", type=float)
        if hour_ts is None:
            raise ValidationError("ts is required.")
        sources = {name: traits.source for name, traits in db.fetch_sensor_traits().items()}
        chain = chain_of(entity_id, sources)
        if len(chain) < 2:
            return jsonify(chain=[], advice=None)

        def link(sensor: str, depth: int) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "entity_id": sensor,
                "depth": depth,
                "friendly_name": None,
                "current": sensor == entity_id,
                "change": None,
                "min": None,
                "max": None,
                "unit": None,
            }
            with contextlib.suppress(NotFound):
                entry["friendly_name"] = db.get_entity(sensor).friendly_name
            metadata = db.get_statistics_metadata(sensor)
            if metadata is None:
                return entry
            entry["unit"] = metadata.unit_of_measurement
            if metadata.has_sum:
                with contextlib.suppress(NotFound):
                    entry["change"] = hour_change(metadata.id, hour_ts)
            else:
                for row in db.fetch_statistics(metadata.id, hour_ts, hour_ts + HOURLY_SECONDS):
                    entry["min"], entry["max"] = row.min, row.max
            return entry

        links = [link(sensor, depth) for sensor, depth in chain]
        by_id = {entry["entity_id"]: entry for entry in links}
        path = [by_id[entity_id]]
        seen = {entity_id}
        while (parent := sources.get(path[0]["entity_id"])) in by_id and parent not in seen:
            path.insert(0, by_id[parent])
            seen.add(str(parent))
        advice = advise(
            [
                Hour(
                    entry["entity_id"],
                    entry["unit"],
                    change=entry["change"],
                    peak=max(
                        (abs(v) for v in (entry["min"], entry["max"]) if v is not None),
                        default=None,
                    ),
                )
                for entry in path
            ]
        )
        return jsonify(chain=links, advice=serialise(advice) if advice else None)

    @app.get("/api/entities/<path:entity_id>/cascade-scope")
    def api_cascade_scope(entity_id: str) -> Response:
        """How many statistics rows correcting at this moment would rewrite.

        Shown before a counter correction is committed. The hourly table is
        never purged, so an old energy reading can carry its error through
        years of running totals, and the user is entitled to know that first.
        """
        state_ts = request.args.get("state_ts", type=float)
        if state_ts is None:
            raise ValidationError("state_ts is required.")
        return jsonify(scope=db.counter_cascade_scope(entity_id, state_ts))

    @app.get("/api/corrections")
    def api_list_corrections() -> Response:
        entity_id = request.args.get("entity_id") or None
        include_restored = request.args.get("include_restored", "1") != "0"
        return jsonify(
            corrections=serialise(
                db.list_corrections(entity_id=entity_id, include_restored=include_restored)
            )
        )

    @app.post("/api/corrections")
    def api_create_correction() -> tuple[Response, int]:
        if not state.onboarding_complete:
            raise ValidationError("Please complete onboarding first.")
        body = json_object()
        for field in ("entity_id", "state_id", "new_value"):
            if body.get(field) in (None, ""):
                raise ValidationError(f"Missing required field: {field}")

        correction = hr_corrections.apply(
            db,
            entity_id=text_field(body, "entity_id"),
            state_id=body["state_id"],
            expected_original=body.get("expected_original"),
            new_value=body["new_value"],
            quality=body.get("quality"),
            note=body.get("note"),
            created_by=current_user(),
        )
        scans.changed(correction.entity_id)
        # The database is already correct. This only refreshes Home
        # Assistant's in-memory statistics, and its failure is not the
        # correction's failure — the UI turns it into "restart to see the
        # change on statistics cards".
        cache_refreshed = hr_corrections.refresh_statistics_cache(db, home_assistant, correction)
        return (
            jsonify(
                correction=serialise(correction),
                statistics_cache_refreshed=cache_refreshed,
            ),
            201,
        )

    @app.post("/api/corrections/<int:correction_id>/restore")
    def api_restore_correction(correction_id: int) -> Response:
        correction = db.restore_correction(correction_id, current_user())
        scans.changed(correction.entity_id)
        return jsonify(correction=serialise(correction))

    @app.post("/api/corrections/restore")
    def api_restore_corrections() -> Response:
        ids = json_object().get("ids")
        if (
            not isinstance(ids, list)
            or not 0 < len(ids) <= MAX_RESTORE
            or not all(type(i) is int for i in ids)
        ):
            raise ValidationError(f"Select between 1 and {MAX_RESTORE} corrections to restore.")
        result = db.restore_corrections(ids, current_user())
        for entity_id in result.entity_ids:
            scans.changed(entity_id)
        return jsonify(result=serialise(result))

    @app.get("/api/corrections/orphaned")
    def api_orphaned_corrections() -> Response:
        """Active corrections a backup restore has silently invalidated.

        A restore reverts states without touching this add-on's audit table
        (design document, 9.11), so a correction can claim to be active while
        no longer describing what is actually stored. Checked on every load of
        the corrections page rather than only at startup, since a restore can
        happen at any time the add-on is running.
        """
        return jsonify(corrections=serialise(db.find_orphaned_corrections()))

    @app.post("/api/corrections/<int:correction_id>/dismiss")
    def api_dismiss_correction(correction_id: int) -> Response:
        correction = db.dismiss_correction(correction_id, current_user())
        return jsonify(correction=serialise(correction))

    @app.get("/api/corrections/export.csv")
    def api_export_corrections_csv() -> Response:
        """The audit trail as CSV, for record-keeping outside this add-on.

        Takes the same filters as GET /api/corrections, so exporting respects
        whatever the user was already looking at (e.g. one entity, or active
        corrections only) rather than always dumping everything.
        """
        entity_id = request.args.get("entity_id") or None
        include_restored = request.args.get("include_restored", "1") != "0"
        corrections = db.list_corrections(entity_id=entity_id, include_restored=include_restored)

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "id",
                "entity_id",
                "sensor_type",
                "state_id",
                "recorded_at",
                "original_value",
                "corrected_value",
                "quality",
                "note",
                "created_at",
                "created_by",
                "restored_at",
                "restored_by",
                "dismissed_at",
                "dismissed_by",
                "stats_corrected",
            ]
        )
        for c in corrections:
            writer.writerow(
                [
                    c.id,
                    csv_text(c.entity_id),
                    c.sensor_type.value,
                    c.state_id,
                    _csv_timestamp(c.state_ts),
                    c.original_value,
                    c.corrected_value,
                    c.quality.value,
                    csv_text(c.note),
                    _csv_timestamp(c.created_at),
                    csv_text(c.created_by),
                    _csv_timestamp(c.restored_at),
                    csv_text(c.restored_by),
                    _csv_timestamp(c.dismissed_at),
                    csv_text(c.dismissed_by),
                    c.stats_corrected,
                ]
            )

        filename = f"history-repair-audit-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        return Response(
            buffer.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/entities/<path:entity_id>/bulk-preview")
    def api_bulk_preview(entity_id: str) -> Response:
        """How many rows a drag-selected range would touch, before saving.

        Read-only: nothing here is written, so the browser can call it freely
        while the user is still adjusting their selection.
        """
        start_ts = query_number("start")
        end_ts = query_number("end")
        if start_ts is None or end_ts is None:
            raise ValidationError("start and end are required.")
        if start_ts >= end_ts:
            raise ValidationError("The start of the range must come before its end.")
        preview = db.bulk_correction_preview(entity_id, start_ts, end_ts)
        return jsonify(preview=serialise(preview))

    @app.post("/api/entities/<path:entity_id>/bulk-correction")
    def api_bulk_correction(entity_id: str) -> tuple[Response, int]:
        if not state.onboarding_complete:
            raise ValidationError("Please complete onboarding first.")
        body = json_object()
        for field in ("start", "end", "strategy"):
            if body.get(field) in (None, ""):
                raise ValidationError(f"Missing required field: {field}")

        result = hr_corrections.apply_bulk(
            db,
            entity_id=entity_id,
            start_ts=number_field(body["start"], "start"),
            end_ts=number_field(body["end"], "end"),
            strategy=text_field(body, "strategy"),
            value=body.get("value"),
            quality=body.get("quality"),
            note=body.get("note"),
            created_by=current_user(),
        )
        scans.changed(entity_id)
        cache_refreshed_hours = hr_corrections.refresh_statistics_cache_bulk(
            db, home_assistant, result
        )
        return (
            jsonify(
                result=serialise(result),
                statistics_cache_refreshed_hours=cache_refreshed_hours,
            ),
            201,
        )

    return app
