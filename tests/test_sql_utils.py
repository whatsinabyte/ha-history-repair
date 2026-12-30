"""Parsing of recorded state strings, shared by the three database adapters."""

from __future__ import annotations

import pytest

from hr_models import SensorType, StatisticsMetadata
from hr_sql_utils import effective_sensor_type, to_float, window_steps


class TestToFloat:
    @pytest.mark.parametrize(("raw", "expected"), [("20.5", 20.5), ("-3", -3.0), (7, 7.0)])
    def test_a_number_is_parsed(self, raw: object, expected: float) -> None:
        assert to_float(raw) == expected

    @pytest.mark.parametrize(
        "raw", [None, "", "unknown", "unavailable", "nan", "NaN", "inf", "-inf", "Infinity"]
    )
    def test_anything_that_is_not_a_finite_reading_is_none(self, raw: object) -> None:
        # Home Assistant skips non-finite states; kept, they turn a bucket's mean
        # into NaN or infinity and graph JSON into invalid JSON.
        assert to_float(raw) is None


class TestWindowSteps:
    @staticmethod
    def _rows(*values: tuple[float, str]) -> list[dict[str, object]]:
        return [
            {"state": state, "last_updated_ts": ts, "shared_attrs": None, "statistics_unit": None}
            for ts, state in values
        ]

    def test_a_changed_reading_is_compared_with_the_one_it_replaced(self) -> None:
        rows = self._rows((0.0, "100"), (10.0, "101"), (20.0, "102"))
        now, before = window_steps(rows, {10.0: "5000"}, True)
        # 100, 101, 102 now; 100, 5000, 102 before: a rise of 4900 and then a reset of 102.
        assert (now, before) == (2.0, 5002.0)

    def test_without_a_changed_reading_both_are_the_same(self) -> None:
        rows = self._rows((0.0, "100"), (10.0, "103"))
        assert window_steps(rows, {}, True) == (3.0, 3.0)

    def test_a_reading_that_was_not_a_number_is_left_out_of_the_old_run(self) -> None:
        rows = self._rows((0.0, "100"), (10.0, "103"))
        assert window_steps(rows, {10.0: "unavailable"}, True) == (3.0, 0.0)


class TestEffectiveSensorType:
    @staticmethod
    def _metadata(has_sum: bool) -> StatisticsMetadata:
        return StatisticsMetadata(
            id=1, statistic_id="sensor.x", mean_type=0, has_sum=has_sum, unit_of_measurement="kWh"
        )

    @pytest.mark.parametrize(
        "seen", [SensorType.UNKNOWN, SensorType.MEASUREMENT, SensorType.COUNTER]
    )
    def test_statistics_with_a_sum_are_a_counters_whatever_the_entity_looked_like(
        self, seen: SensorType
    ) -> None:
        assert effective_sensor_type(seen, self._metadata(True)) is SensorType.COUNTER

    def test_without_a_sum_the_entitys_own_type_stands(self) -> None:
        assert effective_sensor_type(SensorType.MEASUREMENT, self._metadata(False)) is (
            SensorType.MEASUREMENT
        )
        assert effective_sensor_type(SensorType.UNKNOWN, None) is SensorType.UNKNOWN
