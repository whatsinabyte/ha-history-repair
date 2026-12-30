"""Parsing of recorded state strings, shared by the three database adapters."""

from __future__ import annotations

import pytest

from hr_db import InvalidRange
from hr_models import SensorType, StatisticsMetadata
from hr_sql_utils import (
    device_class_of,
    effective_sensor_type,
    is_total_increasing,
    source_of,
    statistics_value,
    to_float,
    unit_of,
    window_steps,
)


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


class TestSourceOf:
    def test_an_entity_id_in_the_source_attribute_is_returned(self) -> None:
        assert source_of('{"source": "sensor.grid_total"}') == "sensor.grid_total"

    @pytest.mark.parametrize(
        "attrs",
        [
            None,
            "",
            "not json",
            "[]",
            "{}",
            '{"source": "Utility meter"}',
            '{"source": "SENSOR.grid"}',
            '{"source": 7}',
            '{"source": null}',
            '{"Source": "sensor.grid"}',
        ],
    )
    def test_anything_else_names_no_source(self, attrs: str | None) -> None:
        assert source_of(attrs) is None


class TestIsTotalIncreasing:
    @pytest.mark.parametrize(
        "attrs",
        [
            None,
            "",
            "not json",
            "[]",
            "{}",
            '{"state_class": "total_increasing"}',
            '{"state_class": "measurement"}',
            '{"state_class": null}',
        ],
    )
    def test_a_counter_is_total_increasing_unless_it_says_it_is_a_total(
        self, attrs: str | None
    ) -> None:
        assert is_total_increasing(attrs) is True

    def test_a_sensor_of_class_total_is_not(self) -> None:
        assert is_total_increasing('{"state_class": "total"}') is False


class TestAttributeReaders:
    @pytest.mark.parametrize(
        ("reader", "key"),
        [(unit_of, "unit_of_measurement"), (device_class_of, "device_class")],
    )
    @pytest.mark.parametrize(
        ("raw", "found"),
        [
            ('{"KEY": "kWh"}', "kWh"),
            ('{"KEY": 5}', None),
            ('{"KEY": null}', None),
            ('{"other": "kWh"}', None),
            ('["kWh"]', None),
            ("not json", None),
            ("", None),
            (None, None),
            (5, None),
        ],
    )
    def test_only_a_text_value_under_the_right_key_is_read(
        self, reader: object, key: str, raw: object, found: str | None
    ) -> None:
        if isinstance(raw, str):
            raw = raw.replace("KEY", key)
        assert reader(raw) == found  # type: ignore[operator]

    def test_the_two_readers_do_not_read_each_others_keys(self) -> None:
        raw = '{"unit_of_measurement": "kWh", "device_class": "energy"}'
        assert (unit_of(raw), device_class_of(raw)) == ("kWh", "energy")


class TestStatisticsValue:
    @staticmethod
    def _row(state: object, unit: str | None, wanted: str | None) -> dict[str, object]:
        attrs = None if unit is None else f'{{"unit_of_measurement": "{unit}"}}'
        return {"state": state, "shared_attrs": attrs, "statistics_unit": wanted}

    def test_a_reading_is_converted_to_the_statistics_unit(self) -> None:
        assert statistics_value(self._row("1500", "Wh", "kWh")) == 1.5

    def test_a_reading_without_a_unit_is_taken_as_it_stands(self) -> None:
        assert statistics_value(self._row("2.5", None, "kWh")) == 2.5

    def test_a_reading_that_is_not_a_number_has_no_value(self) -> None:
        assert statistics_value(self._row("unavailable", "Wh", "kWh")) is None

    def test_units_with_no_conversion_refuse_the_change_in_words(self) -> None:
        with pytest.raises(InvalidRange) as excinfo:
            statistics_value(self._row("5", "kWh", "m³"))
        assert str(excinfo.value) == (
            "Nothing was changed: cannot convert a reading in kWh to statistics kept in m³."
        )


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

    def test_a_replaced_reading_is_compared_in_the_statistics_unit(self) -> None:
        rows = [
            {"state": "1", "last_updated_ts": 0.0, "shared_attrs": None, "statistics_unit": "kWh"},
            {
                "state": "3000",
                "last_updated_ts": 10.0,
                "shared_attrs": '{"unit_of_measurement": "Wh"}',
                "statistics_unit": "kWh",
            },
        ]
        # Now 1, 3 kWh; before 1, then 5000 Wh = 5 kWh.
        assert window_steps(rows, {10.0: "5000"}, True) == (2.0, 4.0)

    def test_a_fall_is_only_a_reset_when_the_total_is_increasing(self) -> None:
        rows = self._rows((0.0, "100"), (10.0, "40"), (20.0, "50"))
        assert window_steps(rows, {}, True) == (50.0, 50.0)
        assert window_steps(rows, {}, False) == (-50.0, -50.0)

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
