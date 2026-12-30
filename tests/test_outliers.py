"""Tests for hr_outliers — automatic candidate detection.

Pure module, so these are mostly property tests: the detector should never
crash on degenerate input (too few readings, a flat series, all-identical
values), and its flags should track the sensitivity threshold monotonically.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from hr_models import HourlyExtreme, SensorTraits
from hr_outliers import (
    Candidate,
    Problem,
    _neighbourhood,
    _robust_deviation,
    _robust_ratio,
    detect_counter_outliers,
    detect_measurement_outliers,
    rank_suspects,
    scan_hourly,
)
from hr_statistics import Reading

START = 1_700_000_000.0


def _readings(*values: float) -> list[Reading]:
    return [Reading(value=v, ts=START + i * 300) for i, v in enumerate(values)]


class TestNeighbourhood:
    # WINDOW_HALF_WIDTH is 5, so the whole-window/local-slice boundary sits
    # at exactly 2*5+1 = 11 points. Found by mutation testing: the existing
    # detector-level tests never exercised a series sitting exactly on that
    # boundary, or an index far enough from the edge to make the slice
    # bounds themselves observable.
    def test_a_series_of_exactly_the_window_size_is_returned_whole(self) -> None:
        values = [float(i) for i in range(11)]
        assert _neighbourhood(values, 0) == values

    def test_a_series_one_longer_than_the_window_is_sliced_around_the_edge(self) -> None:
        values = [float(i) for i in range(12)]
        assert _neighbourhood(values, 0) == values[0:6]

    def test_a_series_one_longer_than_the_window_is_sliced_around_the_middle(self) -> None:
        values = [float(i) for i in range(12)]
        assert _neighbourhood(values, 6) == values[1:12]


class TestRobustDeviation:
    def test_a_lone_differing_value_among_identical_neighbours_is_infinite(self) -> None:
        # MAD and standard deviation both collapse to 0 when every neighbour
        # agrees, so the only signal left is whether the value under test
        # matches them exactly.
        assert _robust_deviation(5.0, [1.0, 1.0, 1.0, 1.0]) == float("inf")
        assert _robust_deviation(1.0, [1.0, 1.0, 1.0, 1.0]) == 0.0


class TestRobustRatio:
    def test_all_zero_neighbours_scores_infinite_ratio_for_any_movement(self) -> None:
        assert _robust_ratio(5.0, [0.0, 0.0, 0.0, 0.0]) == float("inf")
        assert _robust_ratio(0.0, [0.0, 0.0, 0.0, 0.0]) == 0.0

    def test_zero_median_baseline_divides_by_the_standard_deviation(self) -> None:
        import statistics as _statistics

        neighbours = [0.0, 0.0, 0.0, 10.0]
        expected_stdev = _statistics.pstdev(neighbours)
        assert _robust_ratio(5.0, neighbours) == 5.0 / expected_stdev


class TestDetectMeasurementOutliers:
    def test_exactly_the_minimum_reading_count_still_detects(self) -> None:
        readings = _readings(20.0, 20.0, -2000.0)
        candidates = detect_measurement_outliers(readings, threshold=2.0)
        assert {c.value for c in candidates} == {-2000.0}

    def test_a_deviation_exactly_at_threshold_is_not_flagged(self) -> None:
        # neighbourhood [0, 0, 4, 4, 8]: median 4, MAD 4, so both the 0s and
        # the 8 sit at deviation exactly 1.0 — a boundary the strict ">"
        # excludes.
        readings = _readings(0.0, 0.0, 4.0, 4.0, 8.0)
        assert detect_measurement_outliers(readings, threshold=1.0) == []

    def test_candidate_ts_matches_the_flagged_reading(self) -> None:
        readings = _readings(20.0, 20.1, 19.9, 20.2, -2000.0, 20.0, 19.8, 20.1)
        candidates = detect_measurement_outliers(readings)
        assert candidates[0].ts == readings[4].ts

    def test_an_obvious_spike_is_flagged(self) -> None:
        readings = _readings(20.0, 20.1, 19.9, 20.2, -2000.0, 20.0, 19.8, 20.1)
        candidates = detect_measurement_outliers(readings)
        assert {c.value for c in candidates} == {-2000.0}

    def test_normal_variation_is_not_flagged(self) -> None:
        readings = _readings(20.0, 20.2, 19.8, 20.1, 19.9, 20.3, 19.7)
        assert detect_measurement_outliers(readings) == []

    def test_too_few_readings_returns_nothing(self) -> None:
        assert detect_measurement_outliers(_readings(20.0, 21.0)) == []
        assert detect_measurement_outliers([]) == []

    def test_identical_readings_have_no_deviation(self) -> None:
        # Zero standard deviation: every reading agrees, so nothing can be an
        # outlier and the division-by-zero case must not raise.
        assert detect_measurement_outliers(_readings(20.0, 20.0, 20.0, 20.0)) == []

    def test_a_quantized_sensor_with_ordinary_jitter_is_not_flooded(self) -> None:
        # More than half the readings share one exact value (a rounded or
        # quantized sensor), so the median absolute deviation collapses to 0.
        # Before the standard-deviation fallback, every one of the jittered
        # readings below got an infinite deviation regardless of threshold —
        # raising the sensitivity slider did nothing to quiet them down.
        readings = _readings(20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.3, 19.8, 20.2)
        assert detect_measurement_outliers(readings, threshold=3.0) == []

    def test_a_real_spike_is_still_caught_despite_a_quantized_majority(self) -> None:
        readings = _readings(20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.3, 19.8, -2000.0)
        candidates = detect_measurement_outliers(readings, threshold=3.0)
        assert {c.value for c in candidates} == {-2000.0}

    def test_a_higher_threshold_flags_no_more_than_a_lower_one(self) -> None:
        readings = _readings(20.0, 20.1, 19.9, 25.0, 20.0, 19.8, -50.0)
        loose = {c.value for c in detect_measurement_outliers(readings, threshold=1.0)}
        strict = {c.value for c in detect_measurement_outliers(readings, threshold=5.0)}
        assert strict <= loose

    def test_deviation_grows_with_distance_from_the_median(self) -> None:
        readings = _readings(10.0, 10.0, 10.0, 10.0, 30.0)
        candidates = detect_measurement_outliers(readings, threshold=0.5)
        assert candidates
        assert candidates[0].deviation > 0.5

    def test_a_local_anomaly_on_a_slow_ramp_is_not_masked_by_the_trend(self) -> None:
        # A whole-window MAD has its own masking case: a slowly rising series
        # (a battery draining, a temperature ramping through a heating cycle)
        # spans a wide range on its own, inflating the whole-window MAD
        # enough to hide a real local anomaly. Judged against its own local
        # neighbourhood instead, the same anomaly stands out clearly. Values
        # confirmed by hand: a 21-point ramp from 20.0 to 25.0 with a +3.0
        # bump at the midpoint scores deviation 1.83 against the whole
        # window's MAD (masked below the default threshold of 3.0) but 3.67
        # against its local neighbourhood's MAD (correctly flagged).
        values = [20.0 + i * 0.25 for i in range(21)]
        values[10] += 3.0
        readings = _readings(*values)
        candidates = detect_measurement_outliers(readings, threshold=3.0)
        assert {c.value for c in candidates} == {25.5}

    def test_a_dramatic_spike_is_not_masked_by_its_own_inflated_spread(self) -> None:
        # The exact scenario a naive mean/stdev z-score fails on: the spike
        # drags the mean and standard deviation toward itself, dropping its
        # own z-score below threshold. Median/MAD barely move.
        readings = _readings(20.0, 20.1, 19.9, 20.2, -2000.0, 20.0, 19.8, 20.1)
        candidates = detect_measurement_outliers(readings, threshold=3.0)
        assert -2000.0 in {c.value for c in candidates}

    @given(
        values=st.lists(
            st.floats(min_value=-1e4, max_value=1e4, allow_nan=False, allow_infinity=False),
            min_size=0,
            max_size=30,
        )
    )
    def test_never_raises_on_arbitrary_input(self, values: list[float]) -> None:
        detect_measurement_outliers(_readings(*values))

    @given(
        values=st.lists(
            st.floats(min_value=-1e4, max_value=1e4, allow_nan=False, allow_infinity=False),
            min_size=3,
            max_size=30,
        )
    )
    def test_every_candidate_is_one_of_the_input_readings(self, values: list[float]) -> None:
        readings = _readings(*values)
        candidates = detect_measurement_outliers(readings)
        reading_values = {r.value for r in readings}
        assert all(c.value in reading_values for c in candidates)


class TestDetectCounterOutliers:
    def test_exactly_the_minimum_reading_count_still_detects(self) -> None:
        readings = _readings(0.0, 0.0, 1000.0)
        candidates = detect_counter_outliers(readings, threshold=1.0)
        assert {c.value for c in candidates} == {1000.0}

    def test_a_ratio_exactly_at_threshold_is_not_flagged(self) -> None:
        # increments [0, 4, 0, 4]: median baseline 2, so the two 4s sit at
        # ratio exactly 2.0 — a boundary the strict ">" excludes.
        readings = _readings(0.0, 0.0, 4.0, 4.0, 8.0)
        assert detect_counter_outliers(readings, threshold=2.0) == []

    def test_increments_are_differences_not_sums(self) -> None:
        readings = _readings(100.0, 105.0, 110.0, 99999.0, 115.0, 120.0)
        candidates = detect_counter_outliers(readings)
        by_value = {c.value: c.deviation for c in candidates}
        # A correct increment of 110 -> 99999 is 99889; a corrupted "sum"
        # increment of 110 + 99999 would give a completely different
        # deviation while still happening to flag the same reading, so the
        # exact deviation value is what actually pins the arithmetic down.
        assert by_value[99999.0] == 99889 / 5

    def test_candidate_ts_matches_the_reading_after_the_increment(self) -> None:
        readings = _readings(100.0, 105.0, 110.0, 99999.0, 115.0, 120.0)
        candidates = detect_counter_outliers(readings)
        by_value = {c.value: c.ts for c in candidates}
        assert by_value[99999.0] == readings[3].ts
        assert by_value[115.0] == readings[4].ts

    def test_a_series_longer_than_the_window_still_uses_each_points_own_index(self) -> None:
        # With more than WINDOW_HALF_WIDTH*2+1 increments, _neighbourhood
        # takes the local-slice branch, which actually reads the caller's
        # index — a series this short never reaches that branch, so a bug
        # that stopped threading the real index through would go unnoticed.
        readings = _readings(
            100.0,
            105.0,
            110.0,
            115.0,
            120.0,
            125.0,
            130.0,
            135.0,
            140.0,
            145.0,
            150.0,
            155.0,
            160.0,
            99999.0,
            165.0,
        )
        candidates = detect_counter_outliers(readings)
        assert 99999.0 in {c.value for c in candidates}

    def test_a_spike_then_recovery_is_flagged(self) -> None:
        # Both the jump up and the jump back down are large increments.
        readings = _readings(100.0, 105.0, 110.0, 99999.0, 115.0, 120.0)
        candidates = detect_counter_outliers(readings)
        assert {c.value for c in candidates} == {99999.0, 115.0}

    def test_steady_consumption_is_not_flagged(self) -> None:
        readings = _readings(100.0, 105.0, 110.2, 114.8, 120.1, 125.0)
        assert detect_counter_outliers(readings) == []

    def test_too_few_readings_returns_nothing(self) -> None:
        assert detect_counter_outliers(_readings(100.0, 105.0)) == []

    def test_a_meter_reset_does_not_poison_the_baseline(self) -> None:
        # A legitimate reset (value drops to near zero) must not drag the
        # median so far that a real spike elsewhere goes unflagged.
        readings = _readings(500.0, 505.0, 5.0, 10.0, 15.0, 90000.0, 20.0)
        candidates = detect_counter_outliers(readings)
        assert 90000.0 in {c.value for c in candidates}

    def test_a_mostly_idle_counter_is_not_flooded_by_small_movement(self) -> None:
        # Zero baseline increment: the fallback path. Before the
        # standard-deviation fallback, every nonzero increment here got an
        # infinite deviation regardless of threshold — raising the
        # sensitivity slider did nothing to quiet ordinary small movement.
        readings = _readings(50.0, 50.0, 50.0, 50.0, 50.0, 50.0, 52.0, 50.0, 51.0)
        assert detect_counter_outliers(readings, threshold=3.0) == []

    def test_a_flat_counter_still_flags_a_real_jump(self) -> None:
        # Zero baseline increment: the fallback path. A jump large enough
        # relative to the ordinary small movement is still caught.
        readings = _readings(50.0, 50.0, 50.0, 50.0, 50.0, 50.0, 52.0, 50.0, 90000.0)
        candidates = detect_counter_outliers(readings, threshold=3.0)
        assert 90000.0 in {c.value for c in candidates}

    def test_a_spike_that_comes_straight_back_is_flagged_on_an_idle_counter(self) -> None:
        # 100 up to 5000 and back scored 2.6 against the default threshold of 3, because
        # the spread it was judged by included the spike itself.
        values = [100.0] * 15 + [5000.0] + [100.0] * 14
        candidates = detect_counter_outliers(_readings(*values), threshold=3.0)
        assert 5000.0 in {c.value for c in candidates}

    def test_an_idle_counters_small_step_that_goes_back_is_not_a_spike(self) -> None:
        values = [100.0] * 15 + [102.0] + [100.0] * 14
        candidates = detect_counter_outliers(_readings(*values), threshold=3.0)
        assert 102.0 not in {c.value for c in candidates}

    def test_a_perfectly_flat_counter_flags_nothing(self) -> None:
        assert detect_counter_outliers(_readings(50.0, 50.0, 50.0, 50.0)) == []

    @given(
        values=st.lists(
            st.floats(min_value=0.0, max_value=1e5, allow_nan=False, allow_infinity=False),
            min_size=0,
            max_size=30,
        )
    )
    def test_never_raises_on_arbitrary_input(self, values: list[float]) -> None:
        detect_counter_outliers(_readings(*values))

    def test_the_first_reading_is_never_itself_a_candidate(self) -> None:
        # It has no prior reading to form an increment against.
        readings = _readings(99999.0, 100.0, 105.0, 110.0)
        candidates = detect_counter_outliers(readings)
        assert readings[0].ts not in {c.ts for c in candidates}


class TestRankSuspects:
    @staticmethod
    def _readings(values: list[float]) -> list[Reading]:
        return [Reading(value=v, ts=float(i * 60)) for i, v in enumerate(values)]

    def test_the_worst_departure_comes_first_with_a_replacement(self) -> None:
        readings = self._readings([20.0, 20.1, 28.4, 20.1, 20.0, -2000.0, 20.2, 20.1])
        suspects = rank_suspects(readings, detect_measurement_outliers(readings))
        assert [s.value for s in suspects][:2] == [-2000.0, 28.4]
        assert suspects[0].suggested == 20.1

    def test_the_good_reading_after_a_counter_spike_is_not_listed(self) -> None:
        readings = self._readings([10.0, 11.0, 12.0, 9999.0, 14.0, 15.0, 16.0])
        suspects = rank_suspects(readings, detect_counter_outliers(readings))
        assert [s.value for s in suspects] == [9999.0]
        assert suspects[0].suggested == 13.0

    @given(st.lists(st.floats(-1e6, 1e6), min_size=3, max_size=60))
    def test_suspects_are_candidates_in_worst_first_order(self, values: list[float]) -> None:
        readings = self._readings(values)
        candidates = detect_measurement_outliers(readings)
        suspects = rank_suspects(readings, candidates)
        assert {s.ts for s in suspects} <= {c.ts for c in candidates}
        departures = [s.departure for s in suspects]
        assert departures == sorted(departures, reverse=True)


class TestScanHourly:
    @staticmethod
    def _measurement(entity_id: str, highs: list[float]) -> list[HourlyExtreme]:
        return [
            HourlyExtreme(entity_id, i * 3600.0, 18.0 + i % 3, high, None)
            for i, high in enumerate(highs)
        ]

    def test_only_the_sensor_with_the_wild_hour_is_listed(self) -> None:
        steady = [21.0 + i % 4 for i in range(48)]
        wild = [*steady[:20], 900.0, *steady[21:]]
        rows = self._measurement("sensor.a", steady) + self._measurement("sensor.b", wild)
        [problem] = scan_hourly(rows)
        assert (problem.entity_id, problem.value, problem.ts) == ("sensor.b", 900.0, 72000.0)

    def test_a_counter_jump_is_listed(self) -> None:
        totals = [i * 2.0 for i in range(48)]
        totals[30:] = [t + 500 for t in totals[30:]]
        rows = [HourlyExtreme("sensor.e", i * 3600.0, None, None, t) for i, t in enumerate(totals)]
        [problem] = scan_hourly(rows)
        assert (problem.value, problem.ts) == (502.0, 30 * 3600.0)

    def test_too_short_a_history_lists_nothing(self) -> None:
        assert scan_hourly(self._measurement("sensor.a", [21.0, 900.0])) == []


class TestImpossibleValues:
    @staticmethod
    def _rows(values: list[float], entity_id: str = "sensor.a") -> list[HourlyExtreme]:
        return [
            HourlyExtreme(entity_id, hour * 3600.0, value, value, None)
            for hour, value in enumerate(values)
        ]

    def test_a_long_impossible_stretch_is_found_at_its_start(self) -> None:
        # Too long for the habit-based check: half the history is "usual".
        rows = self._rows([50.0] * 30 + [140.0] * 30)
        assert scan_hourly(rows) == []  # half the history is wrong

        [problem] = scan_hourly(rows, {"sensor.a": SensorTraits("humidity", "%")})

        assert problem.certain
        assert problem.ts == 30 * 3600.0
        assert problem.reason == "impossible humidity: too high, for 30 hours"

    @pytest.mark.parametrize(
        ("value", "device_class", "unit"),
        [(65535.0, "power", "W"), (-127.0, "temperature", "°C"), (-999.0, None, None)],
    )
    def test_an_error_code_needs_no_history(
        self, value: float, device_class: str | None, unit: str | None
    ) -> None:
        traits = {"sensor.a": SensorTraits(device_class, unit)}
        [problem] = scan_hourly(self._rows([value]), traits)
        assert problem.reason == f"error code {value:g}"

    @pytest.mark.parametrize(
        ("value", "device_class", "unit"),
        [
            (-40.0, "temperature", "°C"),
            (900.0, "temperature", "°C"),
            (100.0, "humidity", "%"),
            (-127.0, "power", "W"),
            (-500.0, "temperature", "unknown unit"),
        ],
    )
    def test_a_possible_value_is_left_alone(
        self, value: float, device_class: str, unit: str
    ) -> None:
        traits = {"sensor.a": SensorTraits(device_class, unit)}
        assert scan_hourly(self._rows([value]), traits) == []

    def test_certain_problems_rank_above_unusual_ones(self) -> None:
        rows = self._rows([20.0 + i % 3 for i in range(40)] + [900.0]) + self._rows(
            [-999.0], "sensor.b"
        )
        assert [p.entity_id for p in scan_hourly(rows)] == ["sensor.b", "sensor.a"]


class TestScanStretches:
    _rows = staticmethod(TestImpossibleValues._rows)

    @staticmethod
    def _usual(hours: int) -> list[float]:
        return [20.0 + hour % 5 for hour in range(hours)]

    def test_a_stretch_longer_than_two_percent_is_still_found(self) -> None:
        values = self._usual(720)
        values[300:330] = [60.0] * 30

        [problem] = scan_hourly(self._rows(values))

        assert problem.ts == 300 * 3600.0
        assert problem.reason == "far above its usual range, for 30 hours"

    def test_a_sensor_that_mostly_idles_is_not_judged_by_its_middle_half(self) -> None:
        values = [2.0] * 700
        values[::10] = [1500.0 + i for i in range(70)]
        assert scan_hourly(self._rows(values)) == []

    def test_separate_stretches_are_separate_problems_up_to_a_limit(self) -> None:
        values = self._usual(400)
        for start, value in ((50, 70.0), (120, 90.0), (200, 80.0), (300, 60.0)):
            values[start] = value

        found = scan_hourly(self._rows(values))

        assert [p.value for p in found] == [90.0, 80.0, 70.0]

    def test_an_impossible_value_does_not_hide_another_problem(self) -> None:
        values = self._usual(200)
        values[50] = -999.0
        values[120] = 80.0
        assert [p.value for p in scan_hourly(self._rows(values))] == [-999.0, 80.0]

    def test_a_counter_spike_and_its_return_are_one_problem(self) -> None:
        total, rows = 0.0, []
        for hour in range(400):
            total += 1.0 + hour % 3
            spike = 5000.0 if hour == 250 else 0.0
            rows.append(HourlyExtreme("sensor.a", hour * 3600.0, None, None, total + spike))
        assert len(scan_hourly(rows)) == 1


class TestCounterRoundingIsNotASuspect:
    def test_a_rounding_sized_step_in_a_flat_stretch_is_left_alone(self) -> None:
        values = [5.0] * 20 + [5.00002] + [5.0] * 20 + [5.4, 5.8, 6.2, 6.6]
        readings = [Reading(value=v, ts=float(i * 10)) for i, v in enumerate(values)]

        assert [c.ts for c in detect_counter_outliers(readings)] == []


class TestSuggestionRounding:
    @pytest.mark.parametrize(
        ("value", "decimals"),
        [
            (20.0, 0),
            (20.5, 1),
            (20.123456, 3),
            (0.00015, 5),
            (1.5e-05, 6),
            (5e-05, 5),
            (1e16, 0),
            (0.0, 0),
        ],
    )
    def test_small_values_keep_their_significant_decimals(
        self, value: float, decimals: int
    ) -> None:
        from hr_outliers import _decimals

        assert _decimals(value) == decimals

    def test_a_suggestion_between_tiny_neighbours_is_not_rounded_to_zero(self) -> None:
        from hr_outliers import _interpolate

        before = Reading(value=1.5e-05, ts=0.0)
        after = Reading(value=2.5e-05, ts=20.0)
        assert _interpolate(10.0, before, after) == pytest.approx(2.0e-05)


class TestPossibleRange:
    def test_station_pressure_at_altitude_is_not_impossible(self) -> None:
        from hr_outliers import _why_wrong

        traits = SensorTraits("atmospheric_pressure", "hPa")
        assert _why_wrong(650.0, traits) is None
        assert _why_wrong(250.0, traits) == "impossible atmospheric pressure: too low"
        assert _why_wrong(1200.0, traits) == "impossible atmospheric pressure: too high"


class TestScanReportsExactly:
    """What a listed sensor is reported as, down to the wording and the numbers."""

    @staticmethod
    def _counter(entity_id: str, jump: float, at: int = 20) -> list[HourlyExtreme]:
        total, rows = 1000.0, []
        for hour in range(48):
            total += 1.0 + hour % 2
            if hour == at:
                total += jump
            rows.append(HourlyExtreme(entity_id, hour * 3600.0, None, None, total))
        return rows

    def test_a_counter_jump_and_fall_are_described_for_their_own_sensor(self) -> None:
        rows = self._counter("sensor.up", 100.0) + self._counter("sensor.down", -300.0, 35)
        down, up = scan_hourly(rows)
        assert down == Problem("sensor.down", 35 * 3600.0, -298.0, 149.0, "total fell sharply")
        assert up == Problem("sensor.up", 20 * 3600.0, 101.0, 50.5, "unusually large step")

    def test_a_step_of_exactly_five_times_the_usual_one_is_not_listed(self) -> None:
        # The usual step is 2.0, so 10.0 is the limit and only more than that counts.
        assert scan_hourly(self._counter("sensor.x", 9.0)) == []
        assert [p.value for p in scan_hourly(self._counter("sensor.x", 10.0))] == [11.0]

    def test_a_counter_with_too_few_moving_hours_is_left_alone(self) -> None:
        rows = self._counter("sensor.x", 100.0)[:25]  # 24 steps, one of them the jump
        assert [p.value for p in scan_hourly(rows)] == [101.0]
        assert scan_hourly(rows[:24]) == []  # 23 steps: too few to judge by

    @staticmethod
    def _measurement() -> list[HourlyExtreme]:
        rows = [
            HourlyExtreme("sensor.a", h * 3600.0, 10.0 + h % 3, 20.0 + h % 3, None)
            for h in range(48)
        ]
        rows[10] = HourlyExtreme("sensor.a", 10 * 3600.0, 10.0, 60.0, None)
        rows[11] = HourlyExtreme("sensor.a", 11 * 3600.0, 10.0, 60.0, None)
        rows[30] = HourlyExtreme("sensor.a", 30 * 3600.0, -40.0, 22.0, None)
        return rows

    def test_unusual_hours_name_their_direction_length_and_entity(self) -> None:
        below, above = scan_hourly(self._measurement())
        assert below == Problem(
            "sensor.a", 30 * 3600.0, -40.0, 1.3888888888888888, "far below its usual range"
        )
        assert above == Problem(
            "sensor.a",
            10 * 3600.0,
            60.0,
            1.0555555555555556,
            "far above its usual range, for 2 hours",
        )

    def test_a_single_hour_is_not_described_as_a_stretch(self) -> None:
        rows = self._measurement()
        rows[11] = HourlyExtreme("sensor.a", 11 * 3600.0, 11.0, 21.0, None)
        reasons = {p.reason for p in scan_hourly(rows)}
        assert "far above its usual range" in reasons

    def test_hours_exactly_the_gap_apart_are_one_stretch(self) -> None:
        rows = self._measurement()
        rows[11] = HourlyExtreme("sensor.a", 11 * 3600.0, 11.0, 21.0, None)
        rows[13] = HourlyExtreme("sensor.a", 13 * 3600.0, 10.0, 60.0, None)  # 3 hours on
        [above] = [p for p in scan_hourly(rows) if "above" in p.reason]
        assert above.reason.endswith("for 2 hours")

    def test_a_sensor_with_too_few_hours_is_not_judged_against_its_habits(self) -> None:
        rows = self._measurement()
        assert [p for p in scan_hourly(rows[:24]) if p.value == -40.0] == []


class TestCounterSpikeHelpers:
    @pytest.mark.parametrize(
        ("step", "following", "undone"),
        [
            (10.0, -10.0, True),
            (10.0, -8.0, True),  # exactly a fifth short
            (10.0, -12.0, True),  # exactly a fifth over
            (10.0, -7.0, False),
            (10.0, -13.0, False),
            (10.0, 10.0, False),
            (10.0, 0.0, False),
            (-10.0, 10.0, True),
        ],
    )
    def test_a_step_is_undone_within_a_fifth(
        self, step: float, following: float, undone: bool
    ) -> None:
        from hr_outliers import _reverses

        assert _reverses(step, following) is undone

    def test_an_idle_counter_spike_is_scored_by_its_size_against_the_reading(self) -> None:
        from hr_outliers import IDLE_SPIKE_SCALE, _idle_spike

        readings = [Reading(value=v, ts=float(i)) for i, v in enumerate([100.0, 150.0, 100.0])]
        increments = [50.0, -50.0]
        assert _idle_spike(increments, readings, 0) == IDLE_SPIKE_SCALE * 50.0 / 100.0
        # The last step has nothing after it to be undone by.
        assert _idle_spike(increments, readings, 1) == 0.0
        # A step that is not undone scores nothing.
        assert _idle_spike([50.0, 50.0], readings, 0) == 0.0

    def test_a_spike_from_zero_is_infinitely_far_out(self) -> None:
        from hr_outliers import _idle_spike

        readings = [Reading(value=v, ts=float(i)) for i, v in enumerate([0.0, 5.0, 0.0])]
        assert _idle_spike([5.0, -5.0], readings, 0) == float("inf")

    def test_a_step_is_only_judged_when_over_five_times_the_usual_one(self) -> None:
        steady = [float(i) for i in range(9)]  # eight moving steps of 1
        over = detect_counter_outliers(_readings(*steady, 14.0), threshold=0.0)
        assert 14.0 in [c.value for c in over]
        exactly = detect_counter_outliers(_readings(*steady, 13.0), threshold=0.0)
        assert 13.0 not in [c.value for c in exactly]

    def test_with_fewer_than_eight_moving_steps_every_step_is_judged(self) -> None:
        spiked = detect_counter_outliers(_readings(0.0, 1.0, 2.0, 30.0, 4.0, 5.0, 6.0), 3.0)
        assert 30.0 in [c.value for c in spiked]


class TestSuggestionHelpers:
    @pytest.mark.parametrize(
        ("value", "decimals"),
        [
            (20.0, 0),
            (0.0, 0),
            (21.5, 1),
            (1.2345, 3),
            (0.5, 1),
            (0.00015, 5),
            (0.0001234, 6),
            (-0.00015, 5),
        ],
    )
    def test_decimals_follow_the_value(self, value: float, decimals: int) -> None:
        from hr_outliers import _decimals

        assert _decimals(value) == decimals

    def test_one_neighbour_is_the_suggestion_and_none_is_no_suggestion(self) -> None:
        from hr_outliers import _interpolate

        a, b = Reading(value=4.0, ts=0.0), Reading(value=9.0, ts=10.0)
        assert _interpolate(5.0, a, None) == 4.0
        assert _interpolate(5.0, None, b) == 9.0
        assert _interpolate(5.0, None, None) is None
        assert _interpolate(5.0, a, Reading(value=9.0, ts=0.0)) == 4.0
        assert _interpolate(2.0, a, b) == 5.0

    def test_a_value_between_its_neighbours_is_a_step_not_a_suspect(self) -> None:
        readings = _readings(10.0, 10.0, 15.0, 20.0, 20.0)
        for value in (10.0, 20.0):  # exactly on a neighbour is still between
            moved = [*readings]
            moved[2] = Reading(value=value, ts=readings[2].ts)
            assert rank_suspects(moved, [Candidate(readings[2].ts, value, 9.0)]) == []

    def test_the_last_reading_can_be_a_suspect_and_the_first_too(self) -> None:
        readings = _readings(500.0, 10.0, 11.0, 12.0, 900.0)
        found = rank_suspects(
            readings, [Candidate(readings[0].ts, 500.0, 9.0), Candidate(readings[4].ts, 900.0, 9.0)]
        )
        assert [(s.value, s.suggested, s.departure) for s in found] == [
            (900.0, 12.0, 888.0),
            (500.0, 10.0, 490.0),
        ]

    def test_departure_is_the_distance_below_as_well_as_above(self) -> None:
        readings = _readings(10.0, 10.0, -50.0, 10.0, 10.0)
        [suspect] = rank_suspects(readings, [Candidate(readings[2].ts, -50.0, 9.0)])
        assert (suspect.suggested, suspect.departure) == (10.0, 60.0)

    def test_an_error_code_does_not_depend_on_where_the_limits_are(self) -> None:
        from hr_outliers import _why_wrong

        traits = SensorTraits("humidity", "%")
        assert _why_wrong(-0.5, traits) is None
        assert _why_wrong(100.5, traits) is None
        assert _why_wrong(-0.6, traits) == "impossible humidity: too low"
        assert _why_wrong(100.6, traits) == "impossible humidity: too high"
        assert _why_wrong(-127.0, SensorTraits("temperature", "°C")) == "error code -127"
        assert _why_wrong(-127.0, SensorTraits(None, None)) is None


class TestScanThresholds:
    @staticmethod
    def _rows(
        mins: list[float | None], maxes: list[float | None], entity_id: str = "sensor.a"
    ) -> list[HourlyExtreme]:
        return [
            HourlyExtreme(entity_id, h * 3600.0, lo, hi, None)
            for h, (lo, hi) in enumerate(zip(mins, maxes, strict=True))
        ]

    def test_exactly_a_day_of_hours_is_enough_to_judge_by(self) -> None:
        highs = [20.0] * 23 + [60.0]
        assert [p.value for p in scan_hourly(self._rows([10.0] * 24, highs))] == [60.0]
        assert scan_hourly(self._rows([10.0] * 23, highs[:23])) == []

    def test_a_missing_extreme_on_either_side_leaves_too_little_to_judge_by(self) -> None:
        # 30 maxima but only 20 minima: the minima cannot say what is usual.
        mins: list[float | None] = [10.0] * 20 + [None] * 10
        maxes: list[float | None] = [20.0] * 29 + [60.0]
        assert scan_hourly(self._rows(mins, maxes)) == []

    def test_a_flat_sensor_is_judged_against_a_tenth_of_its_level(self) -> None:
        [problem] = scan_hourly(self._rows([20.0] * 30, [20.0] * 29 + [25.0]))
        assert problem.score == 2.5  # (25 - 20) / (20 * 0.1)

    def test_a_flat_sensor_at_zero_is_judged_against_one(self) -> None:
        [problem] = scan_hourly(self._rows([0.0] * 30, [0.0] * 29 + [5.0]))
        assert problem.score == 5.0

    def test_the_usual_range_leaves_out_the_top_and_bottom_two_percent(self) -> None:
        # 100 hours: the two highest and two lowest are the edges, not the usual range.
        highs = [20.0 + h % 5 for h in range(100)]
        highs[0] = highs[1] = 50.0
        found = scan_hourly(self._rows([10.0] * 100, highs))
        assert [(p.value, p.reason) for p in found] == [
            (50.0, "far above its usual range, for 2 hours")
        ]


class TestScanScoring:
    @staticmethod
    def _rows(mins: list[float], maxes: list[float]) -> list[HourlyExtreme]:
        return [
            HourlyExtreme("sensor.a", h * 3600.0, lo, hi, None)
            for h, (lo, hi) in enumerate(zip(mins, maxes, strict=True))
        ]

    def test_a_hour_exactly_one_range_beyond_the_usual_is_not_listed(self) -> None:
        rows = self._rows([10.0] * 48, [20.0] * 47 + [30.0])
        assert scan_hourly(rows) == []
        rows = self._rows([10.0] * 48, [20.0] * 47 + [30.5])
        assert [p.value for p in scan_hourly(rows)] == [30.5]

    def test_the_worst_hour_of_a_low_stretch_is_the_lowest(self) -> None:
        mins = [10.0 + h % 3 for h in range(48)]
        mins[10], mins[11] = -40.0, -60.0
        [problem] = scan_hourly(self._rows(mins, [20.0 + h % 3 for h in range(48)]))
        assert (problem.ts, problem.value) == (11 * 3600.0, -60.0)

    def test_a_tight_middle_half_sets_the_scale_when_it_is_the_narrower_measure(self) -> None:
        highs = [10.2, 10.2, 10.1, 10.1, 10.2, 10.2, 10.1, 10.2, 10.1, 10.1, 10.1, 10.1]
        highs += [10.1] * 7 + [15.0, 10.2, 10.3, 10.1, 10.2, 10.1, 10.1, 10.2, 10.2, 10.1, 10.1]
        highs += [10.1, 10.1, 10.2, 10.1, 10.2, 10.6, 10.1, 10.1, 10.1, 10.1, 10.1, 10.1, 10.1]
        highs += [10.2, 10.1, 10.1, 10.1, 10.2]
        assert len(highs) == 48
        [problem] = scan_hourly(self._rows([10.0] * 48, highs))
        assert problem.score == pytest.approx(8.0)

    def test_the_lower_quartile_of_the_minima_sets_the_scale_of_a_high_hour(self) -> None:
        mins = [20.2, 23, 21, 20, 20, 20.1, 21, 20.2, 20.1, 20, 20.5, 21, 20, 20.5, 20.1, 20.1]
        mins += [20.1, 21, 20.1, 20.5, 21, 20.1, 20.2, 23, 20.5, 20.2, 20, 20.5, 20, 20.5, 20.2]
        mins += [20, 20.2, 20.5, 20, 20, 20.2, 20.1, 21, 20.5, 21, 23, 20.5, 20.5, 20, 20, 20.2]
        mins += [20]
        maxes = [23, 23.1, 21.2, 21, 20.1, 20.2, 22, 20.7, 20.3, 20.5, 21.5, 22, 21, 21.0, 20.6]
        maxes += [20.3, 21.1, 21.5, 20.3, 21.0, 21.1, 20.3, 25.2, 28, 20.7, 20.7, 20.1, 20.7, 21]
        maxes += [20.7, 20.7, 20.1, 20.3, 25.5, 25, 20.5, 25.2, 20.2, 21.2, 21.5, 21.2, 24, 20.6]
        maxes += [20.7, 25, 25, 20.3, 25]
        assert len(mins) == len(maxes) == 48
        assert [(p.value, round(p.score, 3)) for p in scan_hourly(self._rows(mins, maxes))] == [
            (28.0, 1.053)
        ]


class TestCounterScanScoring:
    @staticmethod
    def _rows(steps: list[float]) -> list[HourlyExtreme]:
        total, rows = 1000.0, [HourlyExtreme("sensor.c", 0.0, None, None, 1000.0)]
        for hour, step in enumerate(steps, start=1):
            total += step
            rows.append(HourlyExtreme("sensor.c", hour * 3600.0, None, None, total))
        return rows

    def test_the_usual_step_skips_the_top_two_percent_of_the_moving_ones(self) -> None:
        # 100 moving steps: the usual one is the third largest, 3, so 15 is the limit.
        steps = [1.0] * 96 + [2.0, 3.0, 12.0, 17.0]
        [problem] = scan_hourly(self._rows(steps))
        assert (problem.value, problem.score) == (17.0, 17.0 / 3.0)

    def test_a_spike_that_goes_straight_back_is_one_problem_at_its_largest_step(self) -> None:
        steps = [1.0] * 98 + [100.0, -90.0]
        [problem] = scan_hourly(self._rows(steps))
        assert (problem.value, problem.reason) == (100.0, "unusually large step")

    def test_a_small_rise_is_still_a_rise_and_not_a_fall(self) -> None:
        steps = [0.01] * 100 + [0.5]
        [problem] = scan_hourly(self._rows(steps))
        assert problem.reason == "unusually large step"


class TestCounterSpikeTail:
    def test_a_step_between_five_and_ten_times_the_lower_quartile_is_not_judged(self) -> None:
        # Moving steps 1, 1, 2, 2, 2, 2, 2, 7: the quartile is 2, so only steps over 10 count.
        values = [0.0]
        for step in (1, 1, 2, 2, 2, 2, 2, 7):
            values.append(values[-1] + step)
        assert detect_counter_outliers(_readings(*values), threshold=0.0) == []

    def test_a_counter_with_few_steps_has_no_standard_to_skip_by(self) -> None:
        assert detect_counter_outliers(_readings(0.0, 1.0, 2.0, 3.0, 4.0), threshold=0.0)

    def test_a_suspect_between_its_neighbours_does_not_hide_an_earlier_one(self) -> None:
        readings = _readings(10.0, 10.0, 500.0, 10.0, 10.0, 15.0, 20.0, 20.0)
        found = rank_suspects(
            readings,
            [Candidate(readings[2].ts, 500.0, 9.0), Candidate(readings[5].ts, 15.0, 9.0)],
        )
        assert [s.value for s in found] == [500.0]

    def test_no_decimals_without_a_finite_number(self) -> None:
        from hr_outliers import _decimals

        assert _decimals(float("inf")) == 0

    def test_two_readings_that_do_not_move_do_not_undo_each_other(self) -> None:
        from hr_outliers import _reverses

        assert _reverses(0.0, 0.0) is False


class TestScanSkipsMissingExtremes:
    @staticmethod
    def _rows(mins: list[float | None], maxes: list[float | None]) -> list[HourlyExtreme]:
        return [
            HourlyExtreme("sensor.a", h * 3600.0, lo, hi, None)
            for h, (lo, hi) in enumerate(zip(mins, maxes, strict=True))
        ]

    def test_an_hour_without_a_maximum_does_not_end_the_search_for_high_ones(self) -> None:
        maxes: list[float | None] = [None] * 5 + [20.0] * 42 + [60.0]
        [problem] = scan_hourly(self._rows([10.0] * 48, maxes))
        assert problem.value == 60.0

    def test_an_hour_without_a_minimum_does_not_end_the_search_for_low_ones(self) -> None:
        mins: list[float | None] = [None] * 5 + [10.0] * 42 + [-40.0]
        [problem] = scan_hourly(self._rows(mins, [20.0] * 48))
        assert problem.value == -40.0

    def test_the_usual_step_of_a_short_counter_skips_only_its_largest(self) -> None:
        total, rows = 1000.0, [HourlyExtreme("sensor.c", 0.0, None, None, 1000.0)]
        for hour, step in enumerate([1.0] * 44 + [2.0, 3.0, 4.0, 17.0], start=1):
            total += step
            rows.append(HourlyExtreme("sensor.c", hour * 3600.0, None, None, total))
        # The usual step is the second largest, 4, so 20 is the limit and 17 is under it.
        assert scan_hourly(rows) == []
