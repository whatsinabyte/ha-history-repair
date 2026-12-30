"""Sensors that report in ways a once-every-five-minutes fixture never does.

Home Assistant writes a statistics row for every five-minute bucket while a reading is
held, so a spike held for half an hour is in six buckets, not two; a meter that reports
every ninety seconds puts three readings in a bucket; a sensor's own first hour is short.
After a correction every stored row, the hours around it and (for a counter) every later
total must match what Home Assistant would have compiled from the corrected readings.

Each `check_*` function builds such a sensor through a `Rig` (one per database), stores the
statistics Home Assistant would have written for the spiky readings, corrects the spike
and compares every stored row with a rebuild from scratch. The database-specific part is
only the rig; the three integration suites each run the same list, `SCENARIOS`.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from typing import Any

import pytest

from hr_models import Quality
from hr_statistics import (
    MeasurementBucket,
    Reading,
    recompute_short_term,
    summarise_hourly,
)

T0 = 1_700_000_000 // 3600 * 3600


class Rig:
    """One database, one sensor. Statements are written with `?` for a parameter."""

    entity: str
    attributes_hash: int

    def __init__(self, entity: str) -> None:
        self.entity = entity
        self.attributes_hash = random.SystemRandom().randrange(1, 2**31)

    def run(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        raise NotImplementedError

    def fetch(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        raise NotImplementedError

    def many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        for row in rows:
            self.run(sql, row)

    def adapter(self) -> Any:
        raise NotImplementedError

    def cleanup(self) -> None:
        """Remove everything the scenario added; never raises for a missing piece."""
        found = self.fetch(
            "SELECT metadata_id FROM states_meta WHERE entity_id = ?", (self.entity,)
        )
        stats = self.fetch("SELECT id FROM statistics_meta WHERE statistic_id = ?", (self.entity,))
        self.run("DELETE FROM state_corrections WHERE entity_id = ?", (self.entity,))
        for (stats_id,) in stats:
            for table in ("statistics", "statistics_short_term"):
                self.run(f"DELETE FROM {table} WHERE metadata_id = ?", (stats_id,))  # nosec B608
            self.run("DELETE FROM statistics_meta WHERE id = ?", (stats_id,))
        for (metadata_id,) in found:
            self.run("DELETE FROM states WHERE metadata_id = ?", (metadata_id,))
            self.run("DELETE FROM states_meta WHERE metadata_id = ?", (metadata_id,))
        self.run("DELETE FROM state_attributes WHERE hash = ?", (self.attributes_hash,))


def _build(
    rig: Rig, readings: list[tuple[float, str]], kind: str, state_class: str | None = None
) -> int:
    """Add the sensor's states and its statistics metadata; returns the metadata id."""
    unit = "°C" if kind == "measurement" else "kWh"
    rig.run("INSERT INTO states_meta (entity_id) VALUES (?)", (rig.entity,))
    mid = rig.fetch("SELECT metadata_id FROM states_meta WHERE entity_id = ?", (rig.entity,))[0][0]
    rig.run(
        "INSERT INTO state_attributes (hash, shared_attrs) VALUES (?, ?)",
        (
            rig.attributes_hash,
            json.dumps({"unit_of_measurement": unit, "state_class": state_class}),
        ),
    )
    aid = rig.fetch(
        "SELECT attributes_id FROM state_attributes WHERE hash = ?", (rig.attributes_hash,)
    )[0][0]
    rig.many(
        "INSERT INTO states (metadata_id, state, last_updated_ts, last_reported_ts, attributes_id)"
        " VALUES (?, ?, ?, ?, ?)",
        [(mid, s, t, t, aid) for t, s in readings],
    )
    rig.run(
        "INSERT INTO statistics_meta (statistic_id, source, unit_of_measurement, has_mean,"
        " has_sum, name, mean_type) VALUES (?, 'recorder', ?, NULL, ?, NULL, ?)",
        (rig.entity, unit, kind == "counter", 1 if kind == "measurement" else 0),
    )
    return int(
        rig.fetch("SELECT id FROM statistics_meta WHERE statistic_id = ?", (rig.entity,))[0][0]
    )


def _expected(
    rig: Rig, kind: str, total_increasing: bool = True
) -> tuple[dict[int, tuple[Any, ...]], dict[int, tuple[Any, ...]]]:
    """What Home Assistant stores for the current states: a row for every bucket."""
    rows = rig.fetch(
        "SELECT s.state, s.last_updated_ts FROM states s"
        " JOIN states_meta m ON m.metadata_id = s.metadata_id"
        " WHERE m.entity_id = ? AND s.state NOT IN ('unknown', 'unavailable')"
        " ORDER BY s.last_updated_ts",
        (rig.entity,),
    )
    readings = [Reading(float(state), float(ts)) for state, ts in rows]
    first = int(readings[0].ts // 300) * 300
    last = int(readings[-1].ts // 300) * 300
    short: dict[int, tuple[Any, ...]] = {}
    hourly: dict[int, tuple[Any, ...]] = {}
    if kind == "measurement":
        for start in range(first, last + 300, 300):
            carried = [r for r in readings if r.ts < start][-1:]
            inside = [r for r in readings if start <= r.ts < start + 300]
            b = recompute_short_term(carried + inside, float(start))
            short[start] = (b.mean, b.min, b.max)
        for hour in sorted({s // 3600 * 3600 for s in short}):
            buckets = [
                MeasurementBucket(float(s), *short[s]) for s in short if s // 3600 * 3600 == hour
            ]
            summary = summarise_hourly(buckets, float(hour))
            hourly[hour] = (summary.mean, summary.min, summary.max)
        return short, hourly
    # Home Assistant's own loop: every reading in the bucket, the one carried in first,
    # moves the running total; a fall of more than a tenth is a reset (total_increasing).
    new_state: float | None = None
    old_state: float | None = None
    total = 0.0
    for start in range(first, last + 300, 300):
        carried = [r for r in readings if r.ts < start][-1:]
        inside = [r for r in readings if start <= r.ts < start + 300]
        for reading in carried + inside:
            value = reading.value
            if old_state is None or (total_increasing and new_state and value < 0.9 * new_state):
                if old_state is not None and new_state is not None:
                    total += new_state - old_state
                new_state = value
                old_state = 0.0 if old_state is not None else value
            else:
                new_state = value
        assert new_state is not None and old_state is not None
        stored = total + new_state - old_state
        short[start] = (new_state, stored)
        hourly[start // 3600 * 3600] = (new_state, stored)
        old_state, total = new_state, stored
    return short, hourly


def _seed_statistics(rig: Rig, sid: int, kind: str, total_increasing: bool = True) -> None:
    short, hourly = _expected(rig, kind, total_increasing)
    for table, rows in (("statistics_short_term", short), ("statistics", hourly)):
        columns = "mean, min, max" if kind == "measurement" else "state, sum"
        marks = ", ".join("?" * (3 + len(next(iter(rows.values())))))
        rig.many(
            f"INSERT INTO {table} (created_ts, metadata_id, start_ts, {columns})"  # nosec B608
            f" VALUES ({marks})",
            [(start, sid, start, *values) for start, values in rows.items()],
        )


def _stored(rig: Rig, sid: int, kind: str) -> tuple[dict[int, tuple[Any, ...]], ...]:
    columns = "mean, min, max" if kind == "measurement" else "state, sum"
    out = []
    for table in ("statistics_short_term", "statistics"):
        rows = rig.fetch(
            f"SELECT start_ts, {columns} FROM {table} WHERE metadata_id = ?",  # nosec B608
            (sid,),
        )
        out.append({int(r[0]): tuple(None if v is None else float(v) for v in r[1:]) for r in rows})
    return tuple(out)


def _mismatches(
    rig: Rig, sid: int, kind: str, total_increasing: bool = True, only: str | None = None
) -> list[tuple[Any, ...]]:
    expected = _expected(rig, kind, total_increasing)
    stored = _stored(rig, sid, kind)
    bad: list[tuple[Any, ...]] = []
    for name, got, want in (("short", stored[0], expected[0]), ("hourly", stored[1], expected[1])):
        if only is not None and name != only:
            continue
        for start in sorted(set(got) | set(want)):
            a, b = got.get(start), want.get(start)
            same = (
                a is not None
                and b is not None
                and all(
                    (x is None and y is None)
                    or (x is not None and y is not None and abs(x - y) <= 1e-6 * max(1, abs(y)))
                    for x, y in zip(a, b, strict=True)
                )
            )
            if not same:
                bad.append((name, start, a, b))
    return bad


def _correct(rig: Rig, state: str, new_value: str) -> None:
    state_id = rig.fetch(
        "SELECT s.state_id FROM states s JOIN states_meta m ON m.metadata_id = s.metadata_id"
        " WHERE m.entity_id = ? AND s.state = ?",
        (rig.entity, state),
    )[0][0]
    rig.adapter().apply_correction(
        entity_id=rig.entity,
        state_id=state_id,
        expected_original=None,
        new_value=new_value,
        quality=Quality.SPIKE,
        note=None,
        created_by="test",
        recompute_statistics=True,
    )


def _every_30_minutes(spike: str, kind: str) -> list[tuple[float, str]]:
    readings = [
        (T0 + i * 1800 + 120, str(20 + i % 3) if kind == "measurement" else str(100 + i))
        for i in range(12)
    ]
    readings[2] = (readings[2][0], spike)
    return readings


def _three_to_a_bucket(buckets: int = 24) -> list[tuple[float, str]]:
    """A meter that reports every 90 seconds, rising by 0.1 each time."""
    readings = []
    value = 100.0
    for bucket in range(buckets):
        for k in range(3):
            value += 0.1
            readings.append((T0 + bucket * 300 + k * 90 + 5, f"{value:.1f}"))
    return readings


def check_a_spike_held_for_half_an_hour_in_a_measurement(rig: Rig) -> None:
    sid = _build(rig, _every_30_minutes("500", "measurement"), "measurement")
    _seed_statistics(rig, sid, "measurement")
    _correct(rig, "500", "21")
    assert _mismatches(rig, sid, "measurement") == []


def check_a_spike_held_for_half_an_hour_in_a_counter(rig: Rig) -> None:
    sid = _build(rig, _every_30_minutes("5000", "counter"), "counter")
    _seed_statistics(rig, sid, "counter")
    _correct(rig, "5000", "102")
    assert _mismatches(rig, sid, "counter") == []


def _last_reading(rig: Rig, kind: str) -> None:
    # No later reading ends the hold: the value is in effect for every bucket after it.
    readings = _every_30_minutes("20" if kind == "measurement" else "100", kind)
    spike = "500" if kind == "measurement" else "5000"
    readings[-1] = (readings[-1][0], spike)
    sid = _build(rig, readings, kind)
    _seed_statistics(rig, sid, kind)
    _correct(rig, spike, "21" if kind == "measurement" else "111")
    assert _mismatches(rig, sid, kind) == []


def check_a_spike_on_the_last_measurement_reading(rig: Rig) -> None:
    _last_reading(rig, "measurement")


def check_a_spike_on_the_last_counter_reading(rig: Rig) -> None:
    _last_reading(rig, "counter")


def check_an_hour_the_purge_has_cut_into(rig: Rig) -> None:
    # Five-minute readings of 20, apart from a dip to 5.0 in the first of an hour. The
    # recorder then purges everything before half past: the hourly row stays as it was,
    # made from all twelve buckets, while only six remain to rebuild it from. The hour
    # before it, purged in full, shows the sensor has a past.
    readings = [(T0 - 3600 + i * 300 + 120, "20") for i in range(12)]
    readings += [(T0 + i * 300 + 120, "5" if i == 0 else "20") for i in range(12)]
    readings.append((T0 + 3600 + 120, "20"))
    sid = _build(rig, readings, "measurement")
    _seed_statistics(rig, sid, "measurement")
    rig.run(
        "DELETE FROM statistics_short_term WHERE metadata_id = ? AND start_ts < ?",
        (sid, T0 + 1800),
    )
    rig.run(
        "DELETE FROM states WHERE last_updated_ts < ? AND metadata_id ="
        " (SELECT metadata_id FROM states_meta WHERE entity_id = ?)",
        (T0 + 1800, rig.entity),
    )
    hourly_before = rig.fetch(
        "SELECT mean, min, max FROM statistics WHERE metadata_id = ? AND start_ts = ?", (sid, T0)
    )[0]
    short_before = {
        int(r[0]): float(r[1])
        for r in rig.fetch(
            "SELECT start_ts, mean FROM statistics_short_term WHERE metadata_id = ?", (sid,)
        )
    }
    assert hourly_before[1] == 5.0

    _correct(rig, "20", "21")

    hourly = rig.fetch(
        "SELECT mean, min, max FROM statistics WHERE metadata_id = ? AND start_ts = ?", (sid, T0)
    )[0]
    short_after = {
        int(r[0]): float(r[1])
        for r in rig.fetch(
            "SELECT start_ts, mean FROM statistics_short_term WHERE metadata_id = ?", (sid,)
        )
    }
    shift = sum(short_after[k] - short_before[k] for k in short_before if k < T0 + 3600)
    assert shift > 0
    assert hourly[0] == pytest.approx(hourly_before[0] + shift / 12)
    assert hourly[1] == 5.0  # the minimum lived in the purged half
    assert hourly[2] == pytest.approx(max(hourly_before[2], 21.0))


def check_a_sensors_own_first_hour_is_not_a_purged_one(rig: Rig) -> None:
    # The sensor began at ten past, so its first hour has only ten buckets and nothing was
    # purged: its stored mean is the average of those ten, not of twelve.
    readings = [(T0 + 600 + i * 300 + 120, str(20 + i % 3)) for i in range(18)]
    sid = _build(rig, readings, "measurement")
    _seed_statistics(rig, sid, "measurement")
    _correct(rig, "21", "25")
    assert _mismatches(rig, sid, "measurement") == []


def check_a_total_sensor_that_falls_is_not_a_reset(rig: Rig) -> None:
    # state_class "total" can fall for real (a net balance): only total_increasing
    # sensors treat a drop of more than a tenth as a reset and add the whole reading.
    readings = [(T0 + i * 300 + 120, str(1000 - 100 * i)) for i in range(8)]
    readings[3] = (readings[3][0], "5000")
    sid = _build(rig, readings, "counter", state_class="total")
    _seed_statistics(rig, sid, "counter", total_increasing=False)
    _correct(rig, "5000", "700")
    assert _mismatches(rig, sid, "counter", total_increasing=False) == []


def _spike_among_three(rig: Rig, position: int) -> None:
    # A spike that is not the last of the readings in its bucket adds its rise to the total
    # and then a reset-sized step back down; correcting it has to remove both.
    readings = _three_to_a_bucket()
    index = 30 + position
    good = readings[index][1]
    readings[index] = (readings[index][0], "5000")
    sid = _build(rig, readings, "counter")
    _seed_statistics(rig, sid, "counter")
    _correct(rig, "5000", good)
    assert _mismatches(rig, sid, "counter") == []


def check_a_spike_first_among_three_readings_in_a_bucket(rig: Rig) -> None:
    _spike_among_three(rig, 0)


def check_a_spike_second_among_three_readings_in_a_bucket(rig: Rig) -> None:
    _spike_among_three(rig, 1)


def check_a_spike_last_among_three_readings_in_a_bucket(rig: Rig) -> None:
    _spike_among_three(rig, 2)


def check_an_adjustment_survives_a_correction_among_several_readings(rig: Rig) -> None:
    # Home Assistant's adjust_sum_statistics adds to every row from an hour on. A correction
    # nearby must leave that addition where it is.
    readings = _three_to_a_bucket()
    good = readings[31][1]
    readings[31] = (readings[31][0], "5000")
    sid = _build(rig, readings, "counter")
    _seed_statistics(rig, sid, "counter")
    rig.run(
        "UPDATE statistics_short_term SET sum = sum + 7 WHERE metadata_id = ? AND start_ts >= ?",
        (sid, T0 + 3 * 300),
    )
    rig.run(
        "UPDATE statistics SET sum = sum + 7 WHERE metadata_id = ? AND start_ts >= ?",
        (sid, T0),
    )

    _correct(rig, "5000", good)

    mismatched = _mismatches(rig, sid, "counter")
    assert mismatched
    assert all(abs((got[1] - want[1]) - 7) < 1e-6 for _, _, got, want in mismatched)


def check_the_first_hourly_row_of_a_chain_without_five_minute_rows(rig: Rig) -> None:
    # The states outlive the five-minute rows: the first hourly row is rebuilt from its
    # readings alone, and its total is what they add (not reset to zero).
    readings = _three_to_a_bucket(36)
    good = readings[5][1]
    readings[5] = (readings[5][0], "5000")
    sid = _build(rig, readings, "counter")
    _seed_statistics(rig, sid, "counter")
    rig.run(
        "DELETE FROM statistics_short_term WHERE metadata_id = ? AND start_ts < ?",
        (sid, T0 + 2 * 3600),
    )

    _correct(rig, "5000", good)

    assert _mismatches(rig, sid, "counter", only="hourly") == []


def check_a_long_silence_does_not_cost_a_query_for_every_bucket(rig: Rig) -> None:
    # Correcting the first of two readings three days apart holds it into every bucket in
    # between. The statistics were read once per bucket and hour; the cost, with a lock held,
    # grew with the length of the silence.
    readings = [(T0 + 120, "20"), (T0 + 120 + 3 * 86400, "21")]
    sid = _build(rig, readings, "measurement")
    _seed_statistics(rig, sid, "measurement")
    adapter = rig.adapter()
    real = adapter._statistics_with
    calls: list[int] = []

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real(*args, **kwargs)

    adapter._statistics_with = counting
    try:
        _correct(rig, "20", "22")
    finally:
        del adapter._statistics_with

    assert len(calls) < 20
    assert _mismatches(rig, sid, "measurement") == []


def check_a_row_corrected_twice_is_restored_in_bulk(rig: Rig) -> None:
    readings = _every_30_minutes("5000", "counter")
    sid = _build(rig, readings, "counter")
    _seed_statistics(rig, sid, "counter")
    before = _stored(rig, sid, "counter")
    _correct(rig, "5000", "300")
    _correct(rig, "300", "102")
    ids = [
        row[0]
        for row in rig.fetch("SELECT id FROM state_corrections WHERE entity_id = ?", (rig.entity,))
    ]
    assert len(ids) == 2
    rig.adapter().restore_corrections(ids, "t")
    assert _mismatches(rig, sid, "counter") == []
    assert _stored(rig, sid, "counter") == before


def check_a_correction_in_purged_buckets_ahead_of_the_first_five_minute_row(rig: Rig) -> None:
    # The reading to correct and the one after it are both in five-minute buckets the
    # recorder has purged. The row that is left continues from the hourly total, which the
    # correction has moved: the rise from the corrected reading to the next one (here 2.5)
    # is made in the purged part, so the remaining rows must carry it.
    readings = [
        (T0 + 2000, "100"),
        (T0 + 2400, "103"),
        (T0 + 3900, "103.1"),
        (T0 + 5500, "104"),
        (T0 + 7500, "105"),
    ]
    sid = _build(rig, readings, "counter")
    _seed_statistics(rig, sid, "counter")
    rig.run(
        "DELETE FROM statistics_short_term WHERE metadata_id = ? AND start_ts < ?",
        (sid, T0 + 3600 + 900),
    )
    _correct(rig, "103", "100.5")
    bad = [m for m in _mismatches(rig, sid, "counter") if m[1] >= T0 + 3600 and m[2] is not None]
    assert bad == [], bad


def check_a_reading_held_into_purged_buckets_changes_the_first_row_that_is_left(rig: Rig) -> None:
    # The first reading is corrected up past the second, which is two hours later: the fall
    # (a step of -0.78, not a reset) is made in five-minute buckets the recorder has purged,
    # and the first row that is left has to carry it.
    readings = [
        (T0 + 120, "1000.0"),
        (T0 + 2 * 3600 + 600, "1000.0"),
        (T0 + 2 * 3600 + 3000, "1001.0"),
        (T0 + 3 * 3600 + 600, "1002.0"),
    ]
    sid = _build(rig, readings, "counter")
    _seed_statistics(rig, sid, "counter")
    cut = T0 + 2 * 3600 + 2400
    rig.run("DELETE FROM statistics_short_term WHERE metadata_id = ? AND start_ts < ?", (sid, cut))
    _correct(rig, "1000.0", "1000.78")
    bad = [m for m in _mismatches(rig, sid, "counter") if m[0] == "hourly" or m[1] >= cut]
    assert bad == [], bad


SCENARIOS: list[Callable[[Rig], None]] = [
    value for name, value in sorted(globals().items()) if name.startswith("check_")
]
