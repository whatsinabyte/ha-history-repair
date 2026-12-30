"""Automatic outlier candidate detection.

This flags points on the graph for a user to look at — it never corrects
anything itself. A candidate is a suggestion; the user still makes the call
via the normal correction flow.

The design document's §6 draft SQL has a mismatch worth noting: its comment
says "deviating > threshold × stddev" but the formula it uses is
`threshold * (max - min)`, a range-based check, not a standard-deviation one.

Neither range nor a classical mean/standard-deviation z-score works well here,
and testing this module found why: **a single dramatic outlier inflates its
own detector.** A -2000 spike among readings normally varying by 0.1-0.2 pulls
the mean down to -232 and the standard deviation up to 714 — so the spike's own
z-score drops to about 2.5, below a default threshold of 3.0, and it goes
undetected. This is the standard statistical phenomenon called masking: the
statistics used to judge the outlier are themselves computed from data that
includes it.

This module uses the median and the median absolute deviation (MAD) instead.
Both are robust: half of all readings would have to be outliers before either
one moved. The same reasoning applies to counter sensors, where the document's
`threshold * AVG(increment)` baseline is skewed by the very spike being
searched for, and by ordinary meter resets (large negative increments)
pulling the average down.

A whole-window MAD has its own masking case, though: a slowly creeping or
sloped series (a battery draining over days, a temperature ramping through a
heating cycle) spreads the *whole* window's values across a wide range, which
inflates the window's own MAD and can hide a real anomaly that stands out
clearly against its immediate neighbours but not against the full range of
the trend. Deciding whether a series is stationary or trending first (an ADF
or KPSS test, then reaching for STL decomposition or ARIMA residuals only if
it is not) is how a general-purpose time-series library would resolve this —
but it is more machinery than this tool's job calls for: a Hampel filter
(comparing each reading to the median and MAD of a small local neighbourhood
around it, rather than the whole window) adapts to a local trend without
having to classify the series first, and it collapses to exactly the
whole-window behaviour above when the series is no longer than the
neighbourhood — a strict generalisation, not a separate mode.

Pure module: no I/O, no SQL, no state.
"""

from __future__ import annotations

import math
import statistics as _statistics
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby, pairwise

from hr_models import HourlyExtreme, SensorTraits
from hr_statistics import Reading

# A candidate needs at least this many neighbours to compute a meaningful
# spread; below it, "outlier" is not a well-formed question.
MIN_READINGS_FOR_MEASUREMENT = 3
MIN_READINGS_FOR_COUNTER = 3
# A step must also be this many times a typical one to be worth a look: against
# a flat stretch even a rounding difference stands out locally.
COUNTER_STEP_RATIO = 5.0
# Fewer moving steps than this say nothing about what a typical one is.
MIN_STEPS_TO_JUDGE_BY = 8

# Points on each side of a reading included in its local neighbourhood, so a
# neighbourhood spans up to 2 * WINDOW_HALF_WIDTH + 1 points including the
# reading itself. Small enough to track a slow trend (the neighbourhood is a
# short enough span of the series that the trend within it is close to
# linear, so it does not by itself look like spread) while still leaving
# enough points either side for the median and MAD to mean something. Not
# tied to wall-clock time: home-recorder sensors report on change rather than
# on a fixed schedule, so a point count adapts to however densely a given
# entity happens to report, unlike a fixed time window would.
WINDOW_HALF_WIDTH = 5

DEFAULT_THRESHOLD = 3.0


@dataclass(frozen=True)
class Candidate:
    """One reading flagged as worth a user's attention."""

    ts: float
    value: float
    deviation: float


def _neighbourhood(values: list[float], index: int) -> list[float]:
    """The local window around `index`, clipped at either end of the series.

    A series no longer than the window is returned whole regardless of
    `index`, reproducing the original whole-window behaviour exactly rather
    than merely approximately: a clipped, position-dependent window would
    still give a point near either edge a smaller, skewed neighbourhood even
    when the whole series would comfortably fit inside one window. Only once
    the series is longer than that does a point get the genuinely local,
    position-dependent slice around it.
    """
    if len(values) <= 2 * WINDOW_HALF_WIDTH + 1:
        return values
    lo = max(0, index - WINDOW_HALF_WIDTH)
    hi = min(len(values), index + WINDOW_HALF_WIDTH + 1)
    return values[lo:hi]


def _robust_deviation(value: float, neighbours: list[float]) -> float:
    """How many spread-units `value` sits from its neighbourhood's median.

    MAD is preferred for the same masking reason as the module docstring:
    it barely moves for one bad reading, however extreme. But when more than
    half the neighbourhood shares one exact value — common for a quantized or
    rounded sensor — MAD collapses to 0, and without a fallback every
    differing reading, however small the difference, would score an infinite
    deviation regardless of the sensitivity threshold. Standard deviation
    still has spread to measure in that case, since it is not pinned to the
    majority value the way MAD is, so it takes over as the yardstick. If even
    that is 0, every neighbour is genuinely identical, and any difference at
    all really is the only anomaly there is to find.
    """
    median = _statistics.median(neighbours)
    spread = _statistics.median(abs(v - median) for v in neighbours)
    if spread == 0:
        spread = _statistics.pstdev(neighbours)
    if spread == 0:
        return float("inf") if value != median else 0.0
    return abs(value - median) / spread


def detect_measurement_outliers(
    readings: list[Reading], threshold: float = DEFAULT_THRESHOLD
) -> list[Candidate]:
    """Flag readings whose local deviation exceeds the threshold.

    Each reading is judged against the median and MAD of its own local
    neighbourhood (see WINDOW_HALF_WIDTH), not the whole series — see the
    module docstring for why a whole-window baseline can mask a real anomaly
    on a slowly trending series.
    """
    if len(readings) < MIN_READINGS_FOR_MEASUREMENT:
        return []

    values = [r.value for r in readings]
    candidates = []
    for i, reading in enumerate(readings):
        deviation = _robust_deviation(reading.value, _neighbourhood(values, i))
        if deviation > threshold:
            candidates.append(Candidate(ts=reading.ts, value=reading.value, deviation=deviation))
    return candidates


def _robust_ratio(magnitude: float, neighbours: list[float]) -> float:
    """How many multiples of the local baseline magnitude `magnitude` is.

    Unlike _robust_deviation, this is not centred on the neighbourhood's
    median: an increment's magnitude is already a distance (how much the
    counter moved), so what matters is its ratio to the *typical* movement
    nearby, not its distance from that typical movement. The median is
    preferred as the baseline for the same masking reason as elsewhere in
    this module — a handful of huge spikes, or a meter reset's large
    negative increment, would drag a mean-based baseline toward themselves.
    When more than half the neighbourhood's increments are 0 (a counter idle
    for most of the window), the median collapses to 0, and standard
    deviation of the magnitudes takes over so an ordinary small movement is
    not scored as an infinite multiple of nothing.
    """
    baseline = _statistics.median(neighbours)
    if baseline == 0:
        stdev = _statistics.pstdev(neighbours)
        if stdev == 0:
            return float("inf") if magnitude != 0 else 0.0
        return magnitude / stdev
    return magnitude / baseline


def _reverses(step: float, following: float) -> bool:
    """Whether `following` undoes `step`, give or take a fifth."""
    return step * following < 0 and abs(step + following) <= 0.2 * abs(step)


# How many times over the threshold a spike scores for each whole reading it adds. Chosen
# so a step of a few percent that goes straight back (noise on an idle counter) stays under
# the default threshold while one of the reading's own size (100 up to 200 and back) is
# far above it.
IDLE_SPIKE_SCALE = 50.0


def _idle_spike(increments: list[float], readings: list[Reading], index: int) -> float:
    """How far out a step is that the counter immediately undoes, on an idle counter.

    With most of the neighbourhood standing still there is no typical movement to
    compare with, and the spread of a window that holds the step itself caps a spike's
    score below the threshold (100 up to 5000 and back scored 2.6 against a threshold
    of 3). What marks a spike is that the counter goes straight back; its size is
    judged against the reading it left.
    """
    step = increments[index]
    if index + 1 >= len(increments) or not _reverses(step, increments[index + 1]):
        return 0.0
    level = abs(readings[index].value)
    return float("inf") if level == 0 else IDLE_SPIKE_SCALE * abs(step) / level


def detect_counter_outliers(
    readings: list[Reading], threshold: float = DEFAULT_THRESHOLD
) -> list[Candidate]:
    """Flag meter readings whose increment's local deviation exceeds the
    threshold.

    Increments are compared to their own local neighbourhood's median
    magnitude, not the whole window's, for the same reason as
    detect_measurement_outliers — and because a counter's consumption *rate*
    can itself trend (heating ramping up through the day), which is exactly
    the kind of drift a local neighbourhood tracks and a whole-window
    baseline would flatten into extra apparent spread.

    Every reading after the first can be flagged; the first has no prior
    reading to form an increment from.
    """
    if len(readings) < MIN_READINGS_FOR_COUNTER:
        return []

    increments = [readings[i].value - readings[i - 1].value for i in range(1, len(readings))]
    magnitudes = [abs(x) for x in increments]

    moving = sorted(m for m in magnitudes if m)
    # The lower quartile: a spike is two big steps and must not set the standard.
    typical = moving[len(moving) // 4] if len(moving) >= MIN_STEPS_TO_JUDGE_BY else 0.0

    candidates = []
    for i, magnitude in enumerate(magnitudes):
        if magnitude <= COUNTER_STEP_RATIO * typical:
            continue
        neighbours = _neighbourhood(magnitudes, i)
        deviation = _robust_ratio(magnitude, neighbours)
        if _statistics.median(neighbours) == 0:
            deviation = max(deviation, _idle_spike(increments, readings, i))
        if deviation > threshold:
            candidates.append(
                Candidate(ts=readings[i + 1].ts, value=readings[i + 1].value, deviation=deviation)
            )
    return candidates


@dataclass(frozen=True)
class Suspect:
    """A candidate worth listing: how far off it is, and what to put instead."""

    ts: float
    value: float
    suggested: float
    departure: float


def _decimals(value: float) -> int:
    """How many decimals a suggested value is rounded to, following its neighbours.

    Three, plus any leading zeros of a small value, so that 0.00015 is not rounded to
    nothing; and a plain whole number such as 20.0 keeps none.
    """
    text = repr(value)
    if text.endswith(".0"):
        return 0
    exponent = Decimal(text).as_tuple().exponent
    places = max(-exponent, 0) if isinstance(exponent, int) else 0
    leading = 0 if value == 0 or abs(value) >= 1 else -math.floor(math.log10(abs(value))) - 1
    return min(places, 3 + leading)


def _interpolate(ts: float, before: Reading | None, after: Reading | None) -> float | None:
    """The value a straight line between the two neighbours gives at `ts`."""
    if before is None or after is None:
        side = before or after
        return None if side is None else side.value
    if after.ts == before.ts:
        return before.value
    share = (ts - before.ts) / (after.ts - before.ts)
    value = before.value + share * (after.value - before.value)
    return round(value, max(_decimals(before.value), _decimals(after.value)))


def rank_suspects(readings: list[Reading], candidates: list[Candidate]) -> list[Suspect]:
    """Order candidates by how much they matter, worst first.

    The detectors answer "is this unusual for its neighbourhood?", which on a
    volatile entity is true of a great many ordinary readings. This compares
    each candidate with the nearest readings on either side that were *not*
    flagged. One lying between those two is a step or a ramp, not an error,
    and is left out — which also drops the perfectly good reading a counter
    returns to after a spike. The rest are ordered by their distance from the
    line joining those neighbours, in the entity's own unit.
    """
    flagged = {c.ts for c in candidates}
    before: list[Reading | None] = []
    last: Reading | None = None
    for reading in readings:
        before.append(last)
        if reading.ts not in flagged:
            last = reading

    suspects = []
    following: Reading | None = None
    for index in range(len(readings) - 1, -1, -1):
        reading = readings[index]
        if reading.ts not in flagged:
            following = reading
            continue
        previous = before[index]
        if previous and following:
            low, high = sorted((previous.value, following.value))
            if low <= reading.value <= high:
                continue
        suggested = _interpolate(reading.ts, previous, following)
        if suggested is None:
            continue
        suspects.append(
            Suspect(
                ts=reading.ts,
                value=reading.value,
                suggested=suggested,
                departure=abs(reading.value - suggested),
            )
        )
    suspects.sort(key=lambda s: (-s.departure, s.ts))
    return suspects


# A day of hours: fewer and "what is usual for this sensor" means little.
MIN_HOURS_FOR_SCAN = 24
# How far beyond its usual range, in multiples of that range, an extreme has to
# lie before the sensor is worth listing.
MEASUREMENT_PROBLEM_SCORE = 1.0
# The same, from the middle half of the hours (Tukey's fences, 3 x IQR). The
# check above takes the top and bottom 2% as the edges of usual, so a sensor
# wrong for longer than that counts as usual. This one holds until a quarter
# of the hours are wrong, but says nothing about a sensor that mostly idles.
IQR_FENCE = 3.0
# One sensor must not fill the list.
PROBLEMS_PER_SENSOR = 3
# Flagged hours closer together than this are one problem.
STRETCH_GAP_SECONDS = 3 * 3600
# How many times a counter's usual large hourly step a single step has to be.
COUNTER_PROBLEM_RATIO = 5.0


# Values that cannot be true, per device class and statistics unit. Deliberately
# wide: a boiler and a freezer are both "temperature", and listing a real
# reading as impossible is worse than leaving it to the habit-based check.
_PERCENT = (-0.5, 100.5)
_NEVER_NEGATIVE = (-0.5, None)
_POSSIBLE: dict[tuple[str, str], tuple[float | None, float | None]] = {
    ("temperature", "°C"): (-273.15, 2000.0),
    ("temperature", "°F"): (-459.67, 3600.0),
    ("temperature", "K"): (0.0, 2300.0),
    ("humidity", "%"): _PERCENT,
    ("battery", "%"): _PERCENT,
    ("moisture", "%"): _PERCENT,
    ("power_factor", "%"): (-100.5, 100.5),
    # Station pressure, not pressure at sea level: La Paz is about 650 and the top of
    # Everest about 330, so 800 would call real readings at altitude impossible.
    ("atmospheric_pressure", "hPa"): (300.0, 1100.0),
    ("atmospheric_pressure", "mbar"): (300.0, 1100.0),
    ("carbon_dioxide", "ppm"): _NEVER_NEGATIVE,
    ("pm25", "µg/m³"): _NEVER_NEGATIVE,
    ("illuminance", "lx"): _NEVER_NEGATIVE,
    ("wind_speed", "m/s"): _NEVER_NEGATIVE,
    ("wind_speed", "km/h"): _NEVER_NEGATIVE,
}
# What devices and integrations report when a reading fails.
ERROR_CODES = frozenset(
    {
        -999.0,
        -999.9,
        -9999.0,
        -32768.0,
        -3276.8,
        3276.7,
        32767.0,
        65535.0,
        6553.5,
        2147483647.0,
        4294967295.0,
    }
)
# A disconnected DS18B20 probe.
_TEMPERATURE_ERROR_CODE = -127.0


@dataclass(frozen=True)
class Problem:
    """A sensor whose history holds something that looks wrong."""

    entity_id: str
    ts: float
    value: float
    score: float
    reason: str = ""
    # An impossible value or an error code, as opposed to merely unusual.
    certain: bool = False


def _why_wrong(value: float, traits: SensorTraits) -> str | None:
    """Why this value cannot be a real reading, or None if it might be."""
    if value in ERROR_CODES or (
        value == _TEMPERATURE_ERROR_CODE and traits.device_class == "temperature"
    ):
        return f"error code {value:g}"
    key = (traits.device_class or "", traits.unit or "")
    low, high = _POSSIBLE.get(key, (None, None))
    label = key[0].replace("_", " ")
    if low is not None and value < low:
        return f"impossible {label}: too low"
    if high is not None and value > high:
        return f"impossible {label}: too high"
    return None


def _stretches[T](found: list[tuple[float, T]]) -> list[list[tuple[float, T]]]:
    """Time-ordered (ts, something) pairs, split where there is a gap."""
    stretches: list[list[tuple[float, T]]] = []
    for ts, item in found:
        if stretches and ts - stretches[-1][-1][0] <= STRETCH_GAP_SECONDS:
            stretches[-1].append((ts, item))
        else:
            stretches.append([(ts, item)])
    return stretches


def _for_hours(reason: str, hours: int) -> str:
    return f"{reason}, for {hours} hours" if hours > 1 else reason


def _impossible_problems(
    entity_id: str, rows: list[HourlyExtreme], traits: SensorTraits
) -> tuple[list[Problem], set[float]]:
    """Stretches holding a value that cannot be true, and the hours in them.

    Needs no history to compare with, so a sensor stuck on a wrong value for
    days is found too. Each is placed at its first hour.
    """
    wrong: list[tuple[float, tuple[float, str]]] = []
    for row in rows:
        for value in (row.min, row.max):
            reason = None if value is None else _why_wrong(float(value), traits)
            if value is not None and reason:
                wrong.append((row.start_ts, (float(value), reason)))
                break
    problems = []
    for stretch in _stretches(wrong):
        ts, (value, reason) = stretch[0]
        reason = _for_hours(reason, len(stretch))
        score = float(len(stretch))
        problems.append(Problem(entity_id, ts, value, score, reason, certain=True))
    return problems, {ts for ts, _ in wrong}


def _measurement_problems(entity_id: str, rows: list[HourlyExtreme]) -> list[Problem]:
    """Stretches of hours that reach far outside what the sensor usually does."""
    lows = sorted(r.min for r in rows if r.min is not None)
    highs = sorted(r.max for r in rows if r.max is not None)
    if len(lows) < MIN_HOURS_FOR_SCAN or len(highs) < MIN_HOURS_FOR_SCAN:
        return []
    cut = max(1, len(lows) // 50)
    usual_low = lows[cut]
    usual_high = highs[-1 - cut]
    span = usual_high - usual_low or abs(usual_high) * 0.1 or 1.0
    q1 = lows[len(lows) // 4]
    q3 = highs[len(highs) * 3 // 4]
    fence = IQR_FENCE * (q3 - q1)

    problems = []
    for direction, sign, extreme, edge, quartile in (
        ("above", 1.0, "max", usual_high, q3),
        ("below", -1.0, "min", usual_low, q1),
    ):
        unusual: list[tuple[float, tuple[float, float]]] = []
        for row in rows:
            value = getattr(row, extreme)
            if value is None:
                continue
            score = sign * (value - edge) / span
            if fence > 0:
                score = max(score, sign * (value - quartile) / fence)
            if score > MEASUREMENT_PROBLEM_SCORE:
                unusual.append((row.start_ts, (score, value)))
        for stretch in _stretches(unusual):
            ts, (score, value) = max(stretch, key=lambda hour: hour[1][0])
            reason = _for_hours(f"far {direction} its usual range", len(stretch))
            problems.append(Problem(entity_id, ts, value, score=score, reason=reason))
    return problems


def _counter_problems(entity_id: str, rows: list[HourlyExtreme]) -> list[Problem]:
    totals = [(r.start_ts, r.sum) for r in rows if r.sum is not None]
    steps = [(b[0], b[1] - a[1]) for a, b in pairwise(totals)]
    # Idle hours are left out: a meter that mostly stands still would otherwise
    # make any consumption at all look enormous.
    moving = sorted(abs(step) for _, step in steps if step)
    if len(moving) < MIN_HOURS_FOR_SCAN:
        return []
    usual = moving[-1 - max(1, len(moving) // 50)]
    large = [(ts, step) for ts, step in steps if abs(step) > COUNTER_PROBLEM_RATIO * usual]
    problems = []
    # A spike is a step up and a step back: one stretch, one problem.
    for stretch in _stretches(large):
        ts, step = max(stretch, key=lambda hour: abs(hour[1]))
        reason = "total fell sharply" if step < 0 else "unusually large step"
        problems.append(Problem(entity_id, ts, step, score=abs(step) / usual, reason=reason))
    return problems


def rank_problems(problems: list[Problem]) -> list[Problem]:
    """Certainly wrong first, then the most extreme."""
    return sorted(problems, key=lambda p: (not p.certain, -p.score, p.entity_id))


def scan_hourly(
    rows: list[HourlyExtreme], traits: dict[str, SensorTraits] | None = None
) -> list[Problem]:
    """The sensors worth looking at, most extreme first.

    A coarse pass over hourly statistics, cheap enough to run across every
    sensor. It points at an entity and an hour; finding the reading itself is
    the graph's job. It will miss a mild error that stays inside the sensor's
    usual range.

    `rows` must be grouped by entity and in time order within each.
    """
    problems = []
    for entity_id, group in groupby(rows, key=lambda r: r.entity_id):
        hours = list(group)
        if any(r.min is not None for r in hours):
            known = (traits or {}).get(entity_id, SensorTraits(None, None))
            certain, wrong = _impossible_problems(entity_id, hours, known)
            # What cannot be true says nothing about what is usual.
            rest = [r for r in hours if r.start_ts not in wrong]
            found = certain + _measurement_problems(entity_id, rest)
        else:
            found = _counter_problems(entity_id, hours)
        problems.extend(rank_problems(found)[:PROBLEMS_PER_SENSOR])
    return rank_problems(problems)
