"""Random sensors, random corrections: does every stored row still match a rebuild?

`sparse_scenarios` pins the awkward cases somebody thought of. This module generates the
ones nobody did. From a seed it builds a sensor (a measurement, a counter that resets, or a
total that falls) with readings at irregular gaps, a few of them spikes, stores the
statistics Home Assistant would have compiled, and then maybe purges the old five-minute
rows or adjusts a total. It corrects one to three readings and after each correction
compares every stored row with a rebuild from the readings, by the same port of Home
Assistant's rules the sparse scenarios use. Then it may restore everything in one go and
check that the statistics are back to what they were.

A failing seed is a reproducible case: the message names the seed and what was generated.
Run more of them with HR_RANDOM_CASES=500. The database-specific part is the same `Rig`.
"""

from __future__ import annotations

import os
import random
from typing import Any

from hr_models import Quality
from sparse_scenarios import T0, Rig, _build, _expected, _seed_statistics, _stored

CASES = int(os.environ.get("HR_RANDOM_CASES", "25"))
SEEDS = list(range(CASES))

_GAPS = [30, 60, 90, 90, 120, 300, 300, 420, 900, 1800, 3600, 7200, 3 * 3600]


class _Case:
    """What was generated, kept so a failure can say what it was."""

    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        self.notes.append(text)

    def fail(self, what: str, details: Any) -> str:
        return f"seed {self.seed}: {what}\n  " + "\n  ".join(self.notes) + f"\n  {details}"


def _readings(rng: random.Random, kind: str, purged: bool) -> list[tuple[float, str]]:
    count = rng.randint(14, 60)
    when = T0 + rng.randrange(0, 3600)
    value = 20.0 if kind == "measurement" else 1000.0
    out: list[tuple[float, str]] = []
    for _ in range(count):
        if kind == "measurement":
            value = round(max(value + rng.uniform(-2, 2), -10), 1)
        elif kind == "total":
            value = round(value + rng.uniform(-3, 3), 2)
        elif not purged and rng.random() < 0.03:
            value = round(rng.uniform(0, 5), 2)  # the meter was replaced
        else:
            value = round(value + rng.choice([0, 0, rng.uniform(0, 1.5)]), 2)
        out.append((float(when), repr(value)))
        when += rng.choice(_GAPS)
    spike = "500" if kind == "measurement" else "50000"
    for index in rng.sample(range(count), rng.choice([0, 1, 1, 2])):
        out[index] = (out[index][0], spike)
    return out


def _new_value(rng: random.Random, kind: str, readings: list[tuple[float, str]], i: int) -> str:
    if kind == "measurement":
        return repr(round(rng.uniform(15, 25), 1))
    numbers = [float(s) for _, s in readings if float(s) < 40000]
    before = float(readings[i - 1][1]) if i > 0 else numbers[0]
    after = float(readings[i + 1][1]) if i + 1 < len(readings) else numbers[-1]
    if rng.random() < 0.7 and before < 40000 and after < 40000:
        low, high = sorted((before, after))
        return repr(round(rng.uniform(low, high), 2))
    return repr(round(rng.uniform(min(numbers), max(numbers)), 2))


def _differences(
    rig: Rig,
    sid: int,
    kind: str,
    total_increasing: bool,
    from_short: float,
    adjustment: tuple[float, float] | None,
) -> list[tuple[Any, ...]]:
    """Rows that differ from a rebuild; five-minute rows only from `from_short` on."""
    want_short, want_hourly = _expected(rig, kind, total_increasing)
    got_short, got_hourly = _stored(rig, sid, kind)
    bad: list[tuple[Any, ...]] = []
    for name, got, want in (("short", got_short, want_short), ("hourly", got_hourly, want_hourly)):
        for start in sorted(set(got) | set(want)):
            if name == "short" and start < from_short:
                continue
            a, b = got.get(start), want.get(start)
            if a is None or b is None:
                bad.append((name, start, a, b))
                continue
            if adjustment is not None and kind == "counter" and start >= adjustment[0]:
                b = (b[0], b[1] + adjustment[1])
            if any(
                (x is None) != (y is None)
                or (x is not None and y is not None and abs(x - y) > 1e-6 * max(1.0, abs(y)))
                for x, y in zip(a, b, strict=True)
            ):
                bad.append((name, start, a, b))
    return bad


def _same(
    one: tuple[dict[int, tuple[Any, ...]], ...], other: tuple[dict[int, tuple[Any, ...]], ...]
) -> list[tuple[Any, ...]]:
    bad: list[tuple[Any, ...]] = []
    for name, a, b in zip(("short", "hourly"), one, other, strict=True):
        for start in sorted(set(a) | set(b)):
            x, y = a.get(start), b.get(start)
            if (
                x is None
                or y is None
                or any(abs(p - q) > 1e-6 * max(1.0, abs(q)) for p, q in zip(x, y, strict=True))
            ):
                bad.append((name, start, x, y))
    return bad


def run_case(rig: Rig, seed: int) -> None:
    rng = random.Random(seed)
    case = _Case(seed)
    stat_kind = "measurement" if rng.random() < 0.35 else "counter"
    kind = stat_kind if stat_kind == "measurement" else rng.choice(["counter", "counter", "total"])
    total_increasing = kind != "total"
    purge = rng.random() < 0.35
    readings = _readings(rng, kind, purge)
    case.note(
        f"{kind}: {len(readings)} readings over {(readings[-1][0] - readings[0][0]) / 3600:.1f} h"
    )

    sid = _build(rig, readings, stat_kind, state_class="total" if kind == "total" else None)
    _seed_statistics(rig, sid, stat_kind, total_increasing)

    from_short = 0.0
    short_starts = sorted(_stored(rig, sid, stat_kind)[0])
    if purge and len(short_starts) > 40:
        # The recorder keeps readings longer than five-minute rows. A measurement's hourly
        # rows are only amended when the purge cuts an hour, so cut at an hour boundary.
        step = 3600 if stat_kind == "measurement" else 300
        cut = (short_starts[rng.randrange(14, len(short_starts) - 10)] // step + 1) * step
        if short_starts[0] + 3600 < cut < short_starts[-1] - 600:
            from_short = float(cut)
            rig.run(
                "DELETE FROM statistics_short_term WHERE metadata_id = ? AND start_ts < ?",
                (sid, cut),
            )
            case.note(f"five-minute rows purged before +{(cut - T0) / 3600:.2f} h")

    adjustment: tuple[float, float] | None = None
    hours = sorted(_stored(rig, sid, stat_kind)[1])
    if stat_kind == "counter" and len(hours) > 3 and rng.random() < 0.25:
        start = float(hours[rng.randrange(1, len(hours) - 1)])
        delta = rng.choice([7.0, -3.5, 12.25])
        for table in ("statistics_short_term", "statistics"):
            rig.run(
                f"UPDATE {table} SET sum = sum + ? WHERE metadata_id = ? AND start_ts >= ?",  # nosec B608
                (delta, sid, start),
            )
        adjustment = (start, delta)
        case.note(f"total adjusted by {delta} from +{(start - T0) / 3600:.0f} h")

    before = _stored(rig, sid, stat_kind)
    adapter = rig.adapter()
    for _ in range(rng.randint(1, 3)):
        index = rng.randrange(len(readings))
        new = _new_value(rng, kind, readings, index)
        row = rig.fetch(
            "SELECT s.state_id FROM states s JOIN states_meta m ON m.metadata_id = s.metadata_id"
            " WHERE m.entity_id = ? AND s.last_updated_ts = ?",
            (rig.entity, readings[index][0]),
        )[0]
        adapter.apply_correction(
            entity_id=rig.entity,
            state_id=row[0],
            expected_original=None,
            new_value=new,
            quality=Quality.SPIKE,
            note=None,
            created_by="test",
            recompute_statistics=True,
        )
        readings[index] = (readings[index][0], new)
        case.note(f"reading {index} of {len(readings)} corrected to {new}")
        bad = _differences(rig, sid, stat_kind, total_increasing, from_short, adjustment)
        assert not bad, case.fail("rows differ from a rebuild after the correction", bad[:10])

    if rng.random() < 0.5:
        ids = [
            r[0]
            for r in rig.fetch(
                "SELECT id FROM state_corrections WHERE entity_id = ?", (rig.entity,)
            )
        ]
        adapter.restore_corrections(ids, "test")
        case.note(f"all {len(ids)} corrections restored")
        after = _stored(rig, sid, stat_kind)
        bad = _same(after, before)
        assert not bad, case.fail("rows are not what they were before the corrections", bad[:10])
