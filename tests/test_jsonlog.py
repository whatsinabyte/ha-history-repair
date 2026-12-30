"""The add-on's small JSON state files must survive damage and power cuts."""

from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from hr_adjustments import Adjustment, AdjustmentLog
from hr_dismissals import AcceptedLevels
from hr_jsonlog import read_entries


@pytest.mark.parametrize("content", ["", "{not json", "null", "{}", '[{"entity_id": "a"}]', "[1]"])
def test_a_damaged_accepted_levels_file_is_set_aside_and_read_as_empty(
    tmp_path: Path, content: str, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "accepted_levels.json").write_text(content)
    levels = AcceptedLevels(str(tmp_path))
    with caplog.at_level(logging.WARNING):
        assert levels.entries() == {}
    (aside,) = tmp_path.glob("accepted_levels.json.damaged-*")
    assert aside.read_text() == content
    assert "could not be read" in caplog.text
    # And the log is usable again straight away.
    levels.accept("sensor.a", 5.0, 1.0, "me")
    assert list(levels.entries()) == ["sensor.a"]


@pytest.mark.parametrize("content", ["", "[{]", '{"a": 1}', '[{"nonsense": 1}]'])
def test_a_damaged_adjustment_log_is_set_aside_and_read_as_empty(
    tmp_path: Path, content: str
) -> None:
    path = tmp_path / "total_adjustments.json"
    path.write_text(content)
    assert AdjustmentLog(str(tmp_path)).entries() == []
    assert len(list(tmp_path.glob("total_adjustments.json.damaged-*"))) == 1


def test_one_entry_that_cannot_be_read_does_not_hide_the_others(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # An extra key (written by another version, say) must not make every adjustment vanish,
    # and the file as it was is kept, so the odd entry is not lost when the log is next written.
    log = AdjustmentLog(str(tmp_path))
    for _ in range(2):
        log.add(
            Adjustment(
                id=0,
                entity_id="sensor.e",
                hour_ts=0.0,
                start_ts=1.0,
                old_change=1.0,
                new_change=3.0,
                unit="kWh",
                created_at=3.0,
                created_by="me",
            )
        )
    path = tmp_path / "total_adjustments.json"
    entries = json.loads(path.read_text())
    entries.append({**entries[0], "from_the_future": True})
    path.write_text(json.dumps(entries))

    with caplog.at_level(logging.WARNING):
        assert [e.id for e in log.entries()] == [1, 2]
        log.entries()  # read again: still one copy kept
    assert "could not be read" in caplog.text
    (kept,) = tmp_path.glob("total_adjustments.json.damaged-*")
    assert json.loads(kept.read_text())[-1]["from_the_future"] is True


@pytest.mark.parametrize("code", [errno.EMFILE, errno.EIO, errno.EACCES])
def test_a_failure_to_read_does_not_set_a_good_file_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    # A momentary error says nothing about the contents; moving the file would lose the log.
    log = AdjustmentLog(str(tmp_path))
    log.add(
        Adjustment(
            id=0,
            entity_id="sensor.e",
            hour_ts=0.0,
            start_ts=1.0,
            old_change=1.0,
            new_change=3.0,
            unit="kWh",
            created_at=3.0,
            created_by="me",
        )
    )
    real_open = open

    def flaky(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path).endswith("total_adjustments.json"):
            raise OSError(code, "transient")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", flaky)
    with pytest.raises(OSError):
        log.entries()
    monkeypatch.undo()
    assert [e.id for e in log.entries()] == [1]
    assert not list(tmp_path.glob("*.damaged*"))


def test_a_missing_file_is_empty_and_leaves_nothing_behind(tmp_path: Path) -> None:
    assert AdjustmentLog(str(tmp_path)).entries() == []
    assert os.listdir(tmp_path) == []


def test_an_unmovable_damaged_file_is_still_read_as_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.json"
    path.write_text("[")

    def refuse(src: str, dst: str) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(os, "replace", refuse)
    assert read_entries(str(path), dict) == []


def test_a_written_log_reads_back_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    log = AdjustmentLog(str(tmp_path))
    saved = log.add(
        Adjustment(
            id=0,
            entity_id="sensor.e",
            hour_ts=0.0,
            start_ts=1.0,
            old_change=1.0,
            new_change=3.0,
            unit="kWh",
            created_at=3.0,
            created_by="me",
        )
    )
    assert [e.id for e in log.entries()] == [saved.id]
    assert sorted(os.listdir(tmp_path)) == ["total_adjustments.json"]
