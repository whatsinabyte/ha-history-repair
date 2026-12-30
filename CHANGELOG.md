# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.3] - 2026-12-30

### Changed
- `dev/screenshots.py` retakes the README and documentation screenshots from demo data.

## [0.2.2] - 2026-12-30

### Fixed
- Restoring a correction looked up the sensor's statistics a second time for every correction that was alone in its hour. A PostgreSQL test of that, which depended on the time of day, failed now and then in CI; it and the same checks in the other two suites now use fixed readings.
- The bar with the Close button above a sensor opened from the Entities table now stays in view while the sensor is read. It scrolled away with the page, because the table's wrapper had become the thing it stuck to. Its background is solid, so the
  sensor's text no longer shows through the bar's title as the page scrolls under it.
- Correcting a counter's reading so that the next one is lower, when the five-minute rows
  between them have been purged, left the fall out of every later total: the first row
  that is left was not rebuilt.

### Changed
- The heading of the correction panels keeps its Close button at the right, on the same line, with the cross the other Close button has; a long heading no longer drops it to a line of its own at the left. In the side sheet the heading stays in view while the form scrolls under it.
- A sensor opened inside the list had no padding at its left and right: its title, controls, graph
  and suspects sat against the edge of their block, while the correction panel below them did not.
  They now have the panel's 20 px (14 px on a phone).
- Moving an end of a range selection no longer re-zooms the graph on every click, which made
  the selection seem to jump and the time axis change its numbers. The graph is framed when the
  range opens and moves only when an end would leave it. The ends are labelled left and right,
  their buttons say "reading", and the heading shows how much time the selection covers.
- An entity that was removed from Home Assistant now shows its last reading in the list,
  marked "removed", where the value column was blank. Home Assistant ends a removed entity's
  history with an empty row, and the list showed that row; the time column still shows when it
  was removed. The sensor's page also finds its name and unit again.
- Readings that are `unavailable` or `unknown` are now marked as grey diamonds along the
  bottom of the graph and counted ("2 readings unavailable or unknown, marked along the
  bottom"), where they used to be mentioned as "non-numeric, shown as gaps" with nothing to
  see. Opening one says there is nothing to correct. The server now refuses to write a number
  over one, which the page used to allow by stepping to it, and a bulk correction leaves them
  as they are.
- The **Suspects shown** slider now sets how many suspects are listed (5 to 100, from Fewer to
  More), where it used to set a detection threshold. On a sensor that changes quickly, such as
  solar power read every 10 seconds, the old slider made no visible difference, because hundreds
  of readings were flagged at every position. The list always holds the worst ones, and a line
  under it says how many there are in all. The "Show all" button is gone.
- The screenshots in the README and DOCS are retaken for the current screens, light and dark, on a
  desktop and a phone.
- The statistics fidelity tests can run against statistics that Home Assistant's own code compiled
  from readings dated in the past (`dev/ha_inprocess.py`, about a minute), where a running
  instance took an hour to produce the hourly rows.
- The database test suites also run randomly generated sensors, corrections and restores,
  comparing every stored row with a rebuild from the readings.
- Unit tests now pin what mutation testing showed to be unchecked: the statistics edge cases,
  attribute and unit reading, discovery payloads, decimal commas, row id limits and the exact
  wording of the problem scan.

## [0.2.1] - 2026-12-30

### Fixed

Found by bug-hunt reviews of the data layer, the statistics arithmetic, the web layer and the front end.

- Correcting an old counter reading whose 5-minute rows were already purged no longer drops the rise made in the purged gap from every later total: the first surviving row now counts the readings since the hourly total it continues from.
- Restoring several corrections of the same counter reading in one go no longer leaves the later running totals off: the value the totals were built from is now the newest correction's, in all three adapters. A state row id too large for the database is refused with a 400 instead of failing with a 500.
- An infinite `days` value in a request body is refused with a 400 instead of failing with a 500, and a detection threshold of 0 is used as given instead of being replaced by the default.
- Correcting a counter spike that was not the last reading in its five-minute bucket (a meter
  that reports every few seconds) left the total about the size of the spike too high. The
  total is now rebuilt from every reading, as Home Assistant does, so only a real adjustment
  to a total is carried over.
- A sensor's own first hour is no longer treated as one the recorder's purge had cut into.
- A Home Assistant WebSocket timeout during the handshake is now reported like any other
  refusal: a saved correction no longer shows as an error, and an adjustment to a total is
  no longer left in the log without having been applied.
- Requests from another site (no content type, or marked cross-site by the browser) are
  refused, not only form posts.
- The MQTT publisher keeps trying when the broker is not up yet at start-up, and its
  retained state no longer races with a reconnect.
- A fresh visit to a sensor opens at the top; only a reload or Back returns to the old place.
- The overview, the side list and the "Listed:" note try again by themselves while the first
  scan is still running. Changing the number of days no longer keeps the old list on screen.
- The Dockerfile image labels name History Repair.
- A connection that dies in the middle of a MariaDB write is reported as a connection failure
  again; the rollback on the dead connection used to replace that error with a bare 500.
- An interrupted write on SQLite no longer leaves the write lock held by that thread.
- One adjustment-log or accepted-level entry that cannot be read (written by another
  version, say) no longer hides all the others; the file is kept aside and the rest stay.
- Restoring many corrections looks each sensor up once, not once per correction (about
  35 ms each on MariaDB), and a bulk correction refuses a reading that another correction
  changed while it waited, instead of correcting it a second time.
- On PostgreSQL with a schema named after the login role, counters were read as unknown
  and corrected like measurements. The columns are now found where the tables are, and a
  sensor whose statistics carry a sum always takes the counter path.
- Correcting a reading that was held through a long silence read the statistics once per
  five-minute bucket and hour (minutes, with locks held, for a year-long gap); it is now a
  fixed number of queries.
- The AppArmor profile now allows the network. It still only logs (complain mode), but it
  would have cut the app off from its database, Home Assistant and the broker if enforced.
- Correcting the first reading of a counter's first bucket (or hour, when the five-minute
  rows are gone) no longer resets that total to zero: it is what its readings add.
- **Sensors that report less often than every five minutes** (Zigbee, slow meters) kept
  the wrong value in the statistics after a correction. Home Assistant holds a reading
  in every 5-minute bucket until the next one arrives; only two buckets were rebuilt, so
  the rest still showed the spike, and for a counter every later total stayed inflated.
  Every bucket the reading was held for is rebuilt now, in all three databases.
- A correction next to an **adjusted total** no longer undoes the adjustment, and a
  bucket that held a genuine meter reset keeps the part before the reset.
- The oldest hour the recorder has partly purged keeps its stored mean and its extremes
  when one of its readings is corrected, instead of being rebuilt from the half that is
  left.
- A counter of state class `total` (which can fall for real) is no longer treated as
  having been reset when it drops.
- The statistics now carry in the last state before a bucket as Home Assistant does,
  including after an outage, and skip `nan` and `inf` readings. A reading of `nan` made
  the graph page fail with a server error and its data invalid.
- A spike on a counter that sits idle (100 up to 5000 and back) is found, and small
  steps on an idle counter are no longer listed. Atmospheric pressure below 800 hPa,
  normal at altitude, is no longer called impossible.
- **SQLite**: each request thread has its own connection. One shared connection could
  fail a read, or mix a reading in with another request's write.
- **MariaDB and PostgreSQL**: two identical bulk corrections at once no longer apply
  every row twice; the entity list keeps its order between pages when sort keys are
  equal; MariaDB's search ignores case like the others; a correction's creation time is
  UTC; MariaDB's "record has changed" error and lost connections are reported properly.
- A corrected value is refused if it is too large for the statistics arithmetic
  (above 1e15), written with underscores or non-ASCII digits, or addressed by a row
  number that is not a whole number. A very long user name no longer fails the audit
  write.
- A damaged `accepted_levels.json` or `total_adjustments.json` (after a power cut)
  no longer takes the overview down: it is set aside as `.damaged-<time>` and read as empty. A failure to read the file at all (too many open files, an I/O error) no longer counts as damage and leaves it alone.
  Both are flushed to disk when written.
- Start-up no longer fails when Supervisor drops the connection while the add-on asks
  about MariaDB or MQTT.
- The `needs_review` MQTT sensor comes back after a broker restart or a network drop,
  and no longer logs an error every five minutes before onboarding is done.
- Malformed requests (a body that is not a JSON object, a number that is not one,
  `nan`) get a clear 400 instead of a server error. Form posts from other sites are
  refused. The audit CSV no longer lets a note or user name run as a spreadsheet
  formula. Database error text no longer reaches the browser.
- Closing a sensor opened from the overview after a correction no longer throws the
  reader to the top of the page, and a reload or Back on a sensor's page keeps its
  place. A slow answer for an old sensitivity can no longer overwrite a newer one. While
  the first scan of a large database runs, only two requests wait for it, so the
  add-on's health check is still answered.

### Changed

- CI runs the whole suite against real MariaDB, PostgreSQL, SQLite and MQTT servers, with
  Home Assistant's own recorder schema, which brings the measured coverage from 52% to
  96%. The database tests were skipped in CI before. New tests cover the start-up code
  (31% to 99%), Home Assistant's adjust-total command and the refusal paths of
  adjust-total and its undo, and the onboarding page's failure paths.
- The tests run on Python 3.14, the version the add-on image runs, and CI checks that the
  image still runs it. The workflow runs on Ubuntu 24.04 and retries a stalled browser
  install; the Home Assistant schema it builds from is 2026.12.3. CI actions are pinned to commits, jobs declare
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
