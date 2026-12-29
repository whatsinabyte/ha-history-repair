"""Which sensors are calculated from which.

The recorder does not say how a value was worked out, but integral, utility
meter and derivative sensors name the sensor they read in a `source`
attribute. Following it gives the chain a jump may have travelled down.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from hr_statistics import convert_unit


def chain_of(entity_id: str, sources: Mapping[str, str | None]) -> list[tuple[str, int]]:
    """Every sensor connected to this one, as (entity, depth) in tree order.

    `sources` maps a sensor to the one it reads. Starts at the sensor with no
    source and lists each sensor's readers under it, side branches included.
    A sensor on its own is a chain of one.
    """
    root, seen = entity_id, {entity_id}
    while (parent := sources.get(root)) and parent not in seen:
        root = parent
        seen.add(parent)

    readers: dict[str, list[str]] = {}
    for sensor, source in sources.items():
        if source:
            readers.setdefault(source, []).append(sensor)

    chain: list[tuple[str, int]] = []
    listed: set[str] = set()
    pending = [(root, 0)]
    while pending:
        sensor, depth = pending.pop()
        if sensor in listed:
            continue
        listed.add(sensor)
        chain.append((sensor, depth))
        pending.extend((r, depth + 1) for r in sorted(readers.get(sensor, []), reverse=True))
    return chain


@dataclass(frozen=True)
class Hour:
    """What one sensor did in the hour being judged, as its statistics have it."""

    entity_id: str
    unit: str | None
    change: float | None = None  # of a running total
    peak: float | None = None  # largest reading either way, of a measurement


@dataclass(frozen=True)
class Advice:
    """Where in the chain to start, and why. A suggestion, never acted on."""

    entity_id: str
    reason: str  # "starts_here", "check_readings" or "cannot_tell"


# A total above shows the same fault when its change is this close in size.
SAME_FAULT = (0.5, 2.0)
# How far a source's peak may fall short and still account for an hour's total:
# hourly statistics of an integral do not line up exactly with the power's.
CAPACITY_MARGIN = 1.5


def _in_unit(value: float, unit: str | None, wanted: str | None) -> float | None:
    try:
        return convert_unit(value, unit, wanted)
    except ValueError:
        return None


def advise(path: list[Hour]) -> Advice | None:
    """Where the jump in the last sensor of `path` starts.

    `path` runs from the top of the chain down to the sensor being looked at.
    """
    current = path[-1]
    if current.change is None:
        return None
    size = abs(current.change)

    top = len(path) - 1
    while top > 0:
        above = path[top - 1]
        if above.change is None:
            break
        theirs = _in_unit(above.change, above.unit, current.unit)
        if theirs is None or not SAME_FAULT[0] * size <= abs(theirs) <= SAME_FAULT[1] * size:
            return Advice(path[top].entity_id, "starts_here")
        top -= 1

    origin = path[top]
    if top == 0:
        return Advice(origin.entity_id, "starts_here")

    # A measurement above: could it have added this much in an hour? Only
    # power and energy can be compared, a watt for an hour being a watt-hour.
    source = path[top - 1]
    if source.peak is not None and origin.change is not None:
        watts = _in_unit(source.peak, source.unit, "W")
        energy = _in_unit(origin.change, origin.unit, "Wh")
        if watts is not None and energy is not None and source.unit and origin.unit:
            if abs(energy) > CAPACITY_MARGIN * watts:
                return Advice(origin.entity_id, "starts_here")
            return Advice(source.entity_id, "check_readings")
    return Advice(origin.entity_id, "cannot_tell")
