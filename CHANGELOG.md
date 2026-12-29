# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- CI runs the whole suite against real MariaDB, PostgreSQL, SQLite and MQTT servers, with
  Home Assistant's own recorder schema, which brings the measured coverage from 52% to
  96%. The database tests were skipped in CI before. New tests cover the start-up code
  (31% to 99%), Home Assistant's adjust-total command and the refusal paths of
  adjust-total and its undo, and the onboarding page's failure paths.
- The tests run on Python 3.14 as well as 3.12, and CI checks that the add-on image
  runs a version the tests cover. CI actions are pinned to commits, jobs declare
  their permissions, and a coverage floor is enforced.
- Developer tooling: a `Makefile`, a pre-commit configuration that CI also runs,
  `dev/setup.sh` with `--check` and `--doctor`, and `.editorconfig`. The statistics
  design document moved to `docs/`.
- A weekly dependency audit, and a release workflow that publishes the GitHub
  release from the changelog and refuses a tag that does not match `config.yaml`.

## [0.2.0] - 2026-12-29

### Added

- Screenshots in the README and the user guide, in light and dark, on a desktop and
  a phone. They show demo data.
- A sensor's page shows the chain a sensor is part of (integral, utility meter and
  derivative sensors and what they read), with what each did in that hour.
- **Adjust this total**: change what one hour adds to a counter's running total,
  for a jump with no wrong reading behind it, and undo it on the Corrections
  page.
- A listed sensor shades the listed hour on the graph, and for a counter first shows
  the change per hour of its running total, where the jump is.
- Possible problems now include impossible values for what a sensor measures
  and known error codes, listed first, each entry with its reason.
- A list of possible problems across all sensors, on the first screen.
- A ranked list of suspect readings under the graph, each with a proposed
  replacement, moving to the next after saving.
- A sidebar on the sensor page to move between sensors.
- Zooming the graph with two fingers or a trackpad pinch.
- Restoring several corrections at once: tick boxes, one for readings saved
  together, a filter, and one Restore button.
- Selecting a range without dragging: a suspect takes in the wild readings next
  to it, and each end moves 1 or 10 readings at a time.

### Changed

- A sensor opens under its row in the overview (its name in the problem list
  or in the table) instead of replacing the page. **Close** folds it and the list is where
  it was. The address records the open sensor, so a reload or shared link opens it
  again. The full page, with its sensor picker, is still at `/entity/<id>`.
- The range is chosen with buttons (24 hours, 7 days, 30 days). **Back to the
  listed hour** appears when you have moved away from the hour a problem named.
  The sensitivity slider is now **Suspects shown**, with **More** and **Fewer** at
  its ends, and says that it does not change the problem list.
- Back closes a sensor opened in the overview, and Escape closes it. The bar above
  it names the sensor.
- Colours and sizes meet WCAG AA: the accent, green and orange tones and the muted
  text are darker in the light theme, so text keeps at least 4.5:1 contrast.
  Behind an open sensor the rest of the list is shaded rather than faded. Buttons are at
  least 40px tall on a phone, and every control at least 24px.
- Shorter texts: one notice instead of two on a sensor's page, and shorter
  advice in the chain view.
- Problems that cannot be true are listed; merely unusual ones wait behind a
  button. **Not a problem** takes a level as ordinary for that sensor, and can be
  reset.
- A counter's graph no longer lists rounding-sized steps as suspects.
- Every sensor page has a **Close** that returns to the list where it was left.
- The graph covers the whole chosen range: up to 100,000 readings, the newest
  when there are more, with the drawn line thinned to fit.
- Readings drawn off the edge of the graph are always listed as suspects, one
  entry for each stretch.
- The problem scan reads MariaDB's statistics a day at a time, so it no longer
  reads the whole table or comes close to the read timeout.
- Finding each sensor's oldest reading no longer reads all of its readings,
  which took half a minute on a large MariaDB.
- The problem list also finds values that stay wrong for more than a few hours
  (checked against the middle half of each sensor's hours, IQR), and lists up
  to three separate problems per sensor.
- The problem scan runs at start-up, and an old result is shown while a new one
  is made.
- Possible problems no longer include hours from before a sensor's own oldest
  reading, which could not be corrected.
- Hourly averages for purged periods are hidden until **Show hourly averages**
  is pressed.
- On a phone the sensor page puts the graph first: explanations and settings
  open on demand, and the correction forms are shorter.
- A suspect's proposed value is no longer taken from a neighbourhood that is
  itself wrong.
- The sensor page no longer has a "Back to entities" button, and the
  correction form leaves the graph in view.
- Only listed suspects are marked red on the graph.
- The graph's time axis shows calendar dates.
- Correcting a range of counter readings rebuilds the totals once instead of
  once per reading, which is far faster on a long history.
- The problem scan is kept between screens; a corrected sensor is rescanned.
- Save and restore buttons show that they are working.
- A value typed with a decimal comma is accepted and saved with a point.
- The sensor page links back to the first screen.
- The save button stays in view in the correction form, and a range that cannot
  be saved says why.
- Clicking the graph picks the reading nearest the pointer, not only the
  nearest in time.
- One impossible value no longer flattens the graph: it is marked at the edge,
  with a switch to show the full scale.
- Explanations on the entity page are collapsed to one line.
- The app reads its version from `config.yaml`, so the version is kept in one place.

### Fixed

- Correcting a reading no longer rebuilds every later total from the readings,
  which undid adjustments made to totals.
- Correcting a sensor whose readings were in another unit than its statistics
  (kWh and Wh, say) wrote them unconverted, which could inflate a counter's
  totals enormously. Readings are now converted, and a correction is refused if
  the two units have no known conversion.
- Correcting a counter after a gap in its statistics, or further back than the
  5-minute history, restarted the running total from zero.
- Restoring a measurement correction now also puts back the following
  5-minute statistics bucket, and keeps other corrections made in the same hour.
- Selecting a range now works by touch.
- A rejected adjustment or undo no longer sends Home Assistant's own error text to the
  browser: a fixed message is shown and the details go to the add-on log.

## [0.1.0] - 2026-08-30

Initial release. See [README.md](README.md) and [DOCS.md](DOCS.md) for what
it does.
