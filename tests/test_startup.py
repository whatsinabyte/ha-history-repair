"""The entry point in history_repair.py: what happens between launch and serving.

A mistake here stops the add-on before any request is made, and nothing else in the
suite would notice, since every other test builds the Flask app directly. These tests
run each startup step with its collaborators replaced, so no server is started.
"""

from __future__ import annotations

import logging
import re
import threading
from types import SimpleNamespace
from typing import Any

import pytest

import history_repair
from hr_config import AppConfig, DatabaseConfig, SQLiteConfig
from hr_discovery import DiscoveredMariaDB, DiscoveredMqtt
from hr_fakes import FakeAdapter
from hr_models import HealthReport


def _config(**changes: Any) -> AppConfig:
    values: dict[str, Any] = {
        "db_type": "mariadb",
        "database": DatabaseConfig(
            host="db.local", port=3306, name="homeassistant", user="ha", password=""
        ),
        "sqlite": None,
        "log_level": "INFO",
        "state_dir": "/config",
        "port": 8099,
        "time_format": "24",
    }
    values.update(changes)
    return AppConfig(**values)


def _app_with(adapter: Any) -> Any:
    return SimpleNamespace(extensions={"hr_db": adapter})


class TestLogFormat:
    def test_every_line_has_the_same_shape(self) -> None:
        record = logging.LogRecord(
            "hr.test", logging.WARNING, __file__, 1, "hello %s", ("you",), None
        )
        line = history_repair._UnifiedFormatter().format(record)
        assert re.fullmatch(r"\d\d:\d\d:\d\d\.\d{3} \[WARNING \] hr\.test: hello you", line)

    def test_the_configured_level_and_formatter_reach_the_root_logger(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}
        monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: captured.update(kwargs))
        history_repair.configure_logging("debug")
        assert captured["level"] == logging.DEBUG
        (handler,) = captured["handlers"]
        assert isinstance(handler.formatter, history_repair._UnifiedFormatter)

    def test_an_unknown_level_falls_back_to_info(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, Any] = {}
        monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: captured.update(kwargs))
        history_repair.configure_logging("shouting")
        assert captured["level"] == logging.INFO


class TestDescribeTheDatabaseTarget:
    def test_a_server_is_host_port_and_name(self) -> None:
        assert history_repair._describe_db_target(_config()) == "db.local:3306/homeassistant"

    def test_sqlite_is_its_file(self) -> None:
        config = _config(db_type="sqlite", database=None, sqlite=SQLiteConfig(path="/x/ha.db"))
        assert history_repair._describe_db_target(config) == "sqlite:/x/ha.db"

    def test_a_missing_sqlite_section_is_named_not_a_crash(self) -> None:
        config = _config(db_type="sqlite", database=None, sqlite=None)
        assert history_repair._describe_db_target(config) == "sqlite:(unconfigured)"

    def test_a_missing_server_section_is_named_not_a_crash(self) -> None:
        config = _config(database=None)
        assert history_repair._describe_db_target(config) == "mariadb:(unconfigured)"


class TestNeedsReview:
    def test_nothing_needs_review_before_onboarding_and_nothing_is_queried(self) -> None:
        adapter = FakeAdapter()
        adapter.health = HealthReport(connected=True, audit_table_ready=False)

        def fail() -> list[Any]:
            raise AssertionError("there is no audit table to ask")

        adapter.find_orphaned_corrections = fail  # type: ignore[method-assign]
        assert history_repair.needs_review(adapter) is False

    def test_after_onboarding_it_follows_the_orphaned_corrections(self) -> None:
        adapter = FakeAdapter()
        adapter.health = HealthReport(connected=True, audit_table_ready=True)
        adapter.find_orphaned_corrections = list  # type: ignore[method-assign]
        assert history_repair.needs_review(adapter) is False
        adapter.find_orphaned_corrections = lambda: [object()]  # type: ignore[method-assign]
        assert history_repair.needs_review(adapter) is True


class TestStartupHealth:
    @staticmethod
    def _adapter(**health: Any) -> FakeAdapter:
        adapter = FakeAdapter()
        adapter.health = HealthReport(**{"connected": True, **health})
        return adapter

    def test_a_healthy_database_is_reported_with_its_versions(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = self._adapter(schema_version=53, server_version="MariaDB 11")
        with caplog.at_level(logging.INFO):
            history_repair.report_startup_health(_app_with(adapter))
        assert "Connected to MariaDB 11 (recorder schema 53)" in caplog.text

    def test_a_failed_gate_is_logged_as_an_error_and_does_not_stop_the_server(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = self._adapter(errors=["Recorder schema 20 is too old."])
        history_repair.report_startup_health(_app_with(adapter))
        assert "Startup check failed: Recorder schema 20 is too old." in caplog.text

    def test_warnings_are_logged_beside_a_healthy_report(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = self._adapter(schema_version=53, server_version="x", warnings=["Be careful."])
        with caplog.at_level(logging.INFO):
            history_repair.report_startup_health(_app_with(adapter))
        assert "Startup check warning: Be careful." in caplog.text

    def test_a_health_check_that_raises_is_logged_and_swallowed(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = FakeAdapter()

        def boom() -> HealthReport:
            raise RuntimeError("socket closed")

        monkeypatch.setattr(adapter, "check_health", boom)
        history_repair.report_startup_health(_app_with(adapter))
        assert "Database health check raised during startup" in caplog.text

    def test_orphaned_corrections_are_counted_in_a_warning(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = self._adapter(schema_version=53, server_version="x", audit_table_ready=True)
        monkeypatch.setattr(adapter, "find_orphaned_corrections", lambda: [object(), object()])
        with caplog.at_level(logging.INFO):
            history_repair.report_startup_health(_app_with(adapter))
        assert "2 correction(s) no longer match the recorder database" in caplog.text

    def test_no_orphans_means_no_warning(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = self._adapter(schema_version=53, server_version="x", audit_table_ready=True)
        monkeypatch.setattr(adapter, "find_orphaned_corrections", list)
        with caplog.at_level(logging.INFO):
            history_repair.report_startup_health(_app_with(adapter))
        assert "no longer match" not in caplog.text

    def test_the_audit_table_is_not_consulted_before_it_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = self._adapter(schema_version=53, server_version="x", audit_table_ready=False)

        def forbidden() -> list[Any]:
            raise AssertionError("find_orphaned_corrections must not run before onboarding")

        monkeypatch.setattr(adapter, "find_orphaned_corrections", forbidden)
        history_repair.report_startup_health(_app_with(adapter))

    def test_a_backup_check_that_raises_is_logged_and_swallowed(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = self._adapter(schema_version=53, server_version="x", audit_table_ready=True)

        def boom() -> list[Any]:
            raise RuntimeError("lost connection")

        monkeypatch.setattr(adapter, "find_orphaned_corrections", boom)
        history_repair.report_startup_health(_app_with(adapter))
        assert "Backup consistency check raised during startup" in caplog.text


class TestTheMqttPublisherThread:
    def test_without_a_broker_nothing_is_started(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(history_repair, "discover_mqtt", lambda: None)
        before = threading.active_count()
        history_repair.start_mqtt_publisher(_app_with(FakeAdapter()))
        assert threading.active_count() == before

    def test_a_discovered_broker_gets_a_daemon_thread_with_the_orphan_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        broker = DiscoveredMqtt(
            host="core-mosquitto", port=1883, user=None, password=None, ssl=False
        )
        monkeypatch.setattr(history_repair, "discover_mqtt", lambda: broker)
        adapter = FakeAdapter()
        monkeypatch.setattr(adapter, "find_orphaned_corrections", lambda: [object()])
        started = threading.Event()
        seen: dict[str, Any] = {}

        def fake_loop(discovered: Any, version: str, orphans: Any, stop: Any) -> None:
            seen.update(
                discovered=discovered,
                version=version,
                has_orphans=orphans(),
                thread=threading.current_thread(),
            )
            started.set()

        monkeypatch.setattr(history_repair, "run_publisher_loop", fake_loop)
        history_repair.start_mqtt_publisher(_app_with(adapter))
        assert started.wait(timeout=5)
        assert seen["discovered"] is broker
        assert seen["version"] == history_repair.ADDON_VERSION
        assert seen["has_orphans"] is True
        assert seen["thread"].daemon is True
        assert seen["thread"].name == "mqtt-publisher"


class TestMain:
    @staticmethod
    def _wire(monkeypatch: pytest.MonkeyPatch, config: AppConfig, discovered: Any) -> list[Any]:
        calls: list[Any] = []
        app = SimpleNamespace(extensions={})
        monkeypatch.setattr(AppConfig, "from_env", classmethod(lambda cls: config))
        monkeypatch.setattr(history_repair, "configure_logging", lambda level: None)
        monkeypatch.setattr(history_repair, "discover_mariadb", lambda: discovered)
        monkeypatch.setattr(
            history_repair,
            "create_app",
            lambda used: calls.append(("create_app", used)) or app,
        )
        monkeypatch.setattr(
            history_repair, "report_startup_health", lambda a: calls.append(("health", a))
        )
        monkeypatch.setattr(
            history_repair, "start_mqtt_publisher", lambda a: calls.append(("mqtt", a))
        )
        monkeypatch.setattr(
            history_repair, "serve", lambda a, port: calls.append(("serve", a, port))
        )
        return calls

    def test_starts_the_steps_in_order_and_serves_on_the_configured_port(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        config = _config(port=8123)
        calls = self._wire(monkeypatch, config, None)
        with caplog.at_level(logging.INFO):
            history_repair.main()
        assert [call[0] for call in calls] == ["create_app", "health", "mqtt", "serve"]
        assert calls[-1][2] == 8123
        assert f"History Repair {history_repair.ADDON_VERSION} starting" in caplog.text
        assert "db=db.local:3306/homeassistant" in caplog.text

    def test_a_discovered_mariadb_replaces_the_configured_host(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        found = DiscoveredMariaDB(host="core-mariadb", port=3307, user="svc", password="pw")
        calls = self._wire(monkeypatch, _config(), found)
        with caplog.at_level(logging.INFO):
            history_repair.main()
        used = calls[0][1]
        assert (used.database.host, used.database.port) == ("core-mariadb", 3307)
        assert (
            "Using a MariaDB service discovered via Supervisor at core-mariadb:3307" in caplog.text
        )

    def test_a_discovered_mariadb_is_ignored_for_a_sqlite_install(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        found = DiscoveredMariaDB(host="core-mariadb", port=3307, user="svc", password="pw")
        config = _config(db_type="sqlite", database=None, sqlite=SQLiteConfig(path="/x/ha.db"))
        self._wire(monkeypatch, config, found)
        with caplog.at_level(logging.INFO):
            history_repair.main()
        assert "Using a MariaDB service discovered" not in caplog.text


class TestServe:
    def test_gunicorn_is_configured_for_one_worker_and_the_unified_log_shape(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gunicorn.app.base import BaseApplication

        server: dict[str, Any] = {}
        monkeypatch.setattr(BaseApplication, "run", lambda self: server.setdefault("app", self))
        warmed = threading.Event()
        app = SimpleNamespace(extensions={"warm_scan": warmed.set})

        history_repair.serve(app, 8123)

        gunicorn_app = server["app"]
        assert gunicorn_app.cfg.bind == ["0.0.0.0:8123"]
        assert gunicorn_app.cfg.workers == 1
        assert gunicorn_app.cfg.threads == 4
        assert gunicorn_app.cfg.access_log_format == '%(h)s "%(r)s" %(s)s %(b)s'

        # The worker loads the app and starts the scan warm-up in the background.
        assert gunicorn_app.load() is app
        assert warmed.wait(timeout=5)

        logger = gunicorn_app.cfg.logger_class(gunicorn_app.cfg)
        assert logger.now() == ""
        handlers = logger.error_log.handlers + logger.access_log.handlers
        assert handlers
        assert all(isinstance(h.formatter, history_repair._UnifiedFormatter) for h in handlers)

    def test_an_app_without_a_warm_up_still_loads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from gunicorn.app.base import BaseApplication

        server: dict[str, Any] = {}
        monkeypatch.setattr(BaseApplication, "run", lambda self: server.setdefault("app", self))
        app = SimpleNamespace(extensions={})
        history_repair.serve(app, 8099)
        assert server["app"].load() is app
