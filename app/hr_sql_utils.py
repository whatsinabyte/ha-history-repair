"""Value-parsing helpers shared by every concrete database adapter.

These are not SQL — they are pure Python functions over values a query
returns or a search box supplies — so they live outside any one adapter and
are imported by each of them (hr_mariadb.py, hr_sqlite.py). Every actual SQL
string still lives inside a concrete adapter; nothing here assumes a dialect.
"""

from __future__ import annotations

import json
from typing import Any

from hr_db import InvalidRange
from hr_statistics import convert_unit


def to_float(value: Any) -> float | None:
    """Parse a states.state string, which may be 'unknown', 'unavailable', ''."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def source_of(shared_attrs: str | None) -> str | None:
    """The sensor named in a state's `source` attribute, if it names one."""
    try:
        attrs = json.loads(shared_attrs) if shared_attrs else None
    except (TypeError, ValueError):
        return None
    value = attrs.get("source") if isinstance(attrs, dict) else None
    # Other integrations use "source" for free text; only an entity id counts.
    return value if isinstance(value, str) and value.startswith("sensor.") else None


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
