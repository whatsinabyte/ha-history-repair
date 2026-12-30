"""Statistics computed by Home Assistant's own code, from readings dated in the past.

The fidelity tests compare this project's statistics arithmetic with what Home
Assistant itself stores. A running instance (dev/ha_core.sh) only produces those rows
as the clock passes: a 5-minute row every five minutes, an hourly one on the hour. This
starts Home Assistant inside this process instead, writes readings with timestamps over
the last few hours, and hands each 5-minute period to Home Assistant's own statistics
compiler. The rows come out of the same code the real recorder runs, in under a minute.

Run it with the Home Assistant environment, with that environment's bin directory on
PATH (Home Assistant installs the packages its default components need, with uv, the
first time):

    PATH="$PWD/.venv-ha-schema/bin:$PATH" \\
      .venv-ha-schema/bin/python dev/ha_inprocess.py .devdb/sqlite/ha_test_inprocess.db

The result is a SQLite recorder database with one arithmetic-mean sensor, one
total_increasing energy counter with a meter reset in it, and the statistics for both.
Then:

    HR_HA_SQLITE=.devdb/sqlite/ha_test_inprocess.db \\
      .venv-check/bin/python -m pytest tests/test_statistics_fidelity.py

Nothing here touches a real installation: the database is created fresh each time.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import math
import os
import random
import shutil
import sys
import tempfile
import time

HOURS = 6
TEMPERATURE = "sensor.inprocess_temperature"
ENERGY = "sensor.inprocess_energy"


def _readings(first: float, last: float) -> list[tuple[float, str, str]]:
    """(timestamp, entity_id, state), irregularly spaced as Home Assistant records on change."""
    rng = random.Random(53)
    out: list[tuple[float, str, str]] = []
    ts = first
    while ts < last:
        out.append(
            (ts, TEMPERATURE, f"{20 + 3 * math.sin(ts / 2400) + rng.uniform(-0.2, 0.2):.2f}")
        )
        ts += rng.choice([7, 13, 29, 41, 67, 113])
    total = 1000.0
    ts = first
    reset_at = first + (last - first) / 2
    reset_done = False
    while ts < last:
        if not reset_done and ts >= reset_at:
            total = 3.0  # a meter that was replaced
            reset_done = True
        else:
            total += rng.choice([0.0, 0.01, 0.02, 0.05])
        out.append((ts, ENERGY, f"{total:.3f}"))
        ts += rng.choice([31, 59, 97, 151])
    return sorted(out)


def _write_config(config_dir: str) -> None:
    with open(os.path.join(config_dir, "configuration.yaml"), "w", encoding="utf-8") as handle:
        handle.write(
            "homeassistant:\n  time_zone: UTC\n  latitude: 52\n  longitude: 5\n"
            "  unit_system: metric\n"
            f"recorder:\n  db_url: sqlite:///{config_dir}/ha.db\n  commit_interval: 0\n"
            "sensor:\n"
        )


async def _run(config_dir: str) -> None:
    from homeassistant import bootstrap, runner
    from homeassistant.components.recorder import get_instance, util
    from homeassistant.components.recorder.tasks import StatisticsTask

    config = runner.RuntimeConfig(
        config_dir=config_dir,
        skip_pip=False,
        safe_mode=False,
        verbose=False,
        log_rotate_days=None,
        log_file=None,
        log_no_color=True,
        debug=False,
        open_ui=False,
    )
    hass = await bootstrap.async_setup_hass(config)
    if hass is None:
        raise SystemExit("Home Assistant did not start")
    await hass.async_start()
    instance = get_instance(hass)
    await instance.async_db_ready

    end = (int(time.time()) // 3600) * 3600  # the last whole hour: every period below is complete
    first = end - HOURS * 3600
    attributes = {
        TEMPERATURE: {"state_class": "measurement", "unit_of_measurement": "°C"},
        ENERGY: {
            "state_class": "total_increasing",
            "device_class": "energy",
            "unit_of_measurement": "kWh",
        },
    }
    for timestamp, entity_id, state in _readings(first, end):
        hass.states.async_set(entity_id, state, attributes[entity_id], timestamp=timestamp)
    await instance.async_block_till_done()

    # Home Assistant looks for the reading in force when a period opens (the carry-in of
    # its time-weighted mean) only if its cache says the database holds states that old.
    # The cache was filled when this recorder started, a moment ago, so refill it.
    def refill_oldest_state_cache() -> None:
        with util.session_scope(hass=hass, read_only=True) as session:
            instance.states_manager.load_from_db(session)

    await instance.async_add_executor_job(refill_oldest_state_cache)

    for period in range(HOURS * 12):
        start = dt.datetime.fromtimestamp(first + period * 300, dt.UTC)
        instance.queue_task(StatisticsTask(start, False))
    await instance.async_block_till_done()
    await hass.async_stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("output", help="where to write the SQLite recorder database")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hr-inprocess-") as config_dir:
        _write_config(config_dir)
        asyncio.run(_run(config_dir))
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        shutil.copyfile(os.path.join(config_dir, "ha.db"), args.output)
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
