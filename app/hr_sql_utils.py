"""Value-parsing helpers shared by every concrete database adapter.

These are not SQL — they are pure Python functions over values a query
returns or a search box supplies — so they live outside any one adapter and
are imported by each of them (hr_mariadb.py, hr_sqlite.py). Every actual SQL
string still lives inside a concrete adapter; nothing here assumes a dialect.
"""

from __future__ import annotations

import json
import math
from typing import Any

from hr_db import InvalidRange
from hr_models import SensorType, StatisticsMetadata
from hr_statistics import convert_unit, reading_increase


def is_removed(last_updated_ts: object, newest_state: object) -> bool:
    """Whether an entity's newest row is the empty one Home Assistant writes on removal."""
    return last_updated_ts is not None and newest_state in (None, "")


def require_numeric_state(state: object) -> None:
    """Refuse to correct a reading that is not a number, such as 'unavailable'.

    Such a state says the sensor had no value. Writing a number over it would invent a
    reading, and for a calculated sensor the fix belongs in what it is calculated from.
    """
    if to_float(state) is None:
        raise InvalidRange(
            f"Nothing was changed: this reading is '{state}', not a number, so there is "
            "nothing to correct. If the sensor is calculated from others, fix the readings "
            "it is calculated from."
        )


def to_float(value: Any) -> float | None:
    """Parse a states.state string, which may be 'unknown', 'unavailable', ''.

    'nan' and 'inf' parse as floats but are not readings: Home Assistant skips
    them, and one would turn a bucket's mean into NaN or infinity.
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def source_of(shared_attrs: str | None) -> str | None:
    """The sensor named in a state's `source` attribute, if it names one."""
    try:
        attrs = json.loads(shared_attrs) if shared_attrs else None
    except (TypeError, ValueError):
        return None
    value = attrs.get("source") if isinstance(attrs, dict) else None
    # Other integrations use "source" for free text; only an entity id counts.
    return value if isinstance(value, str) and value.startswith("sensor.") else None


def is_total_increasing(shared_attrs: str | None) -> bool:
    """Whether Home Assistant treats a drop in this sensor's readings as a meter reset.

    Only for `state_class: total_increasing`. A sensor of class `total` (a net balance,
    say) can fall for real, and only a change of `last_reset` marks a reset. When the
    attributes do not say, a counter is taken to be total_increasing, as it always was.
    """
    try:
        attrs = json.loads(shared_attrs) if shared_attrs else None
    except (TypeError, ValueError):
        return True
    return not (isinstance(attrs, dict) and attrs.get("state_class") == "total")


def unit_of(shared_attrs: str | None) -> str | None:
    """The unit_of_measurement in a state's attributes JSON."""
    try:
        attrs = json.loads(shared_attrs) if shared_attrs else None
    except (TypeError, ValueError):
        return None
    value = attrs.get("unit_of_measurement") if isinstance(attrs, dict) else None
    return value if isinstance(value, str) else None


def statistics_value(row: Any) -> float | None:
    """A reading row (state, shared_attrs, statistics_unit) in the statistics unit."""
    value = to_float(row["state"])
    if value is None:
        return None
    try:
        return convert_unit(value, unit_of(row["shared_attrs"]), row["statistics_unit"])
    except ValueError as exc:
        raise InvalidRange(f"Nothing was changed: {exc}.") from exc


def effective_sensor_type(
    sensor_type: SensorType, stats_metadata: StatisticsMetadata | None
) -> SensorType:
    """The type whose statistics path a correction must take.

    The statistics metadata says what the stored rows are: with a sum they are a running
    total, whatever the entity was classified as. Taking the measurement path on those
    would write means into a counter's rows and skip the cascade.
    """
    if stats_metadata is not None and stats_metadata.has_sum:
        return SensorType.COUNTER
    return sensor_type


def window_steps(
    rows: list[Any], old_values: dict[float, str], total_increasing: bool
) -> tuple[float, float]:
    """(increase now, increase before the correction) over a window's reading rows.

    `rows` are reading rows, the one carried in first; `old_values` maps the time of each
    reading being changed to the state it had before.
    """
    now: list[float] = []
    before: list[float] = []
    for row in rows:
        value = statistics_value(row)
        if value is not None:
            now.append(value)
        old = old_values.get(float(row["last_updated_ts"]))
        if old is None:
            if value is not None:
                before.append(value)
            continue
        changed = statistics_value({**dict(row), "state": old})
        if changed is not None:
            before.append(changed)
    return reading_increase(now, total_increasing), reading_increase(before, total_increasing)


def escape_like(term: str) -> str:
    """Escape the wildcards a user's search term must not smuggle into LIKE."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def device_class_of(shared_attrs: str | None) -> str | None:
    """The device_class in a state's attributes JSON, if it has a usable one."""
    try:
        attrs = json.loads(shared_attrs) if shared_attrs else None
    except (TypeError, ValueError):
        return None
    value = attrs.get("device_class") if isinstance(attrs, dict) else None
    return value if isinstance(value, str) else None
