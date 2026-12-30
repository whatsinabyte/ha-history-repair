# History Repair — User Guide

You've found the bad reading. Now here's how to fix it.

---

## Before you start

**Take a backup.** This app writes directly to your recorder database.
Every change it makes is logged and reversible from inside the app, but a
full Home Assistant backup is your safety net for anything a database-level
tool like this one can't reach. Create one from **Settings → System →
Backups** — the app's own onboarding will ask you to confirm you've done
this before it lets you correct anything.

**You need a supported recorder:** the default SQLite database, or an
external MariaDB or PostgreSQL that your `configuration.yaml`'s `recorder:`
section points at. If none of these apply, the app won't be able to
connect.

**SQLite installs need a wide filesystem grant.** SQLite is a single file
(`home-assistant_v2.db`), not a server this app can connect to over the
network — and Supervisor has no way to mount just that one file, so reaching
it means mounting the whole configuration directory it lives in: automations,
`secrets.yaml`, every other integration's config, all of it. This is wider
than most apps ask for, and there's no way around it while SQLite stays a
plain file. If you run MariaDB or PostgreSQL instead, this app never
touches anything outside its own database connection — the grant is simply
unused in that mode, though Supervisor still requires it be declared for
either mode to work.

---

## Configuration

| Option | Default | Meaning |
|---|---|---|
| `db_type` | `sqlite` | `sqlite`, `mariadb`, or `postgres` — pick whichever your recorder actually is. |
| `db_path` | `/homeassistant/home-assistant_v2.db` | Where the recorder file lives. Only used in `sqlite` mode; the default is correct for a standard install. |
| `db_host` | `core-mariadb` | Your database server's hostname. Only used in `mariadb`/`postgres` mode. The default matches the official MariaDB app. |
| `db_port` | `0` | Its port. `0` means "the standard port for whichever `db_type` you picked" (3306 for MariaDB, 5432 for PostgreSQL) — you only need to set this if your server runs on a non-standard port. |
| `db_name` | `homeassistant` | The database the recorder writes to. |
| `db_user` | `homeassistant` | The user to connect as. |
| `db_password` | *(empty)* | That user's password. Stored encrypted by the Supervisor, never shown back to you. |
| `log_level` | `info` | Raise to `debug` when reporting a problem. |
| `time_format` | `24` | `12` or `24`-hour clock for timestamps shown in the app. |

**Already running the official MariaDB app?** History Repair detects
it automatically at startup and uses its connection details in preference to
`db_host`/`db_port`/`db_user`/`db_password` above — you don't need to copy
anything in by hand. The manual fields above are still what's used for an
external database Home Assistant doesn't know about, or if automatic
detection finds nothing.

**Running an MQTT broker?** (The official Mosquitto app, or any other.)
History Repair finds it the same way, and — with no configuration
needed — publishes a `needs_review` sensor: on whenever a correction this
app made no longer matches what's in your database (see [Keeping your
audit trail honest](#keeping-your-audit-trail-honest) below), off otherwise.
Put it on a dashboard, or wire an automation to it, without opening this
app at all.

In `mariadb`/`postgres` mode, the database user needs `SELECT` and `UPDATE`
on the recorder database, plus `CREATE` for the one table this app adds —
the official MariaDB app grants all of these by default. In `sqlite` mode
there's no separate database user; file permissions on
`home-assistant_v2.db` are what govern access, and the filesystem mount
above is what makes the file reachable at all.

---

## First run

**1. Backup confirmation.** A checkbox — not a formality. Read the warning
above first.

**2. Connection test.** Checks three things and shows you each result: that
the database is reachable, that its schema is one this app understands
(schema version 28 or later — Home Assistant 2022.4 or newer), and that it
can be written to.

**3. Where to find it.** The app appears in your sidebar. Prefer it on a
dashboard instead? The embed YAML is shown with a copy button.

![The onboarding page](https://raw.githubusercontent.com/whatsinabyte/ha-history-repair/main/screenshots/onboarding-desktop-light.png)

Finishing onboarding creates one new table, `state_corrections`, for the
audit trail. Nothing else about your recorder database changes.

---

## Correcting a value

**Find the sensor.** The first screen lists **possible problems** over the last
7, 30 or 90 days, each with its reason. First come values that cannot be true
for what the sensor measures (humidity above 100 %, a temperature below absolute
zero) and codes devices send when a reading fails (-999, 65535, and -127 for
temperature). The limits are deliberately wide, and counters are not checked
this way. After them come values far outside the sensor's usual range, most
extreme first. "Usual" is judged two ways, and either is enough: from all but
the highest and lowest 2 % of hours, and, for a sensor whose readings vary most
of the time, from the middle half of the hours. The second still works when a
sensor has been wrong for days. A sensor can be listed up to three times, once
for each separate stretch. Problems that cannot be true come first. Values that are merely far from a
sensor's usual range wait behind **Also unusual**. **Not a problem** accepts a
level for that sensor, from zero up to the value listed, and stops listing
anything within it; reset it under **Accepted levels**.

![Possible problems above the list of sensors](https://raw.githubusercontent.com/whatsinabyte/ha-history-repair/main/screenshots/overview-desktop-light.png)

Choosing a sensor's name opens it under that row, with the graph around that
hour shaded. **Close**, or the Escape key, folds it again. For a counter, a graph of the change per hour in its running total
comes first: that is what the scan judged, and a jump there need not show in the
readings. The scan
reads the hourly statistics, so it covers every sensor at once, but it misses a
mild error that stays within a sensor's usual range, and sensors without
statistics. Hours from before a sensor's oldest reading are left out: they
could not be corrected.

The scan runs when the app starts, and its result is kept, so moving between
screens does not repeat it. A sensor you correct or restore is looked at again
straight away. A result older than ten minutes is still shown at once while a
new one is made, so what Home Assistant has recorded in the meantime appears the
next time you open the list. The app's log says how long each part of the scan
took.

The graph holds up to 100,000 readings, the newest when a range has more. A busy
sensor's line is thinned to fit the screen, keeping the highest and lowest
value in each stretch of time; zooming in shows every reading. Readings off the
edge of the graph are always listed as suspects, one entry for each stretch.

Home Assistant also records moments when a sensor had no value at all, stored as
`unavailable` or `unknown`. These are not numbers, so they are not on the value
scale: each is a grey diamond along the bottom of the graph, and the line above the
graph counts them. Hover one to see which it is. Opening one explains that there is
nothing to correct, and none can be changed: writing a number there would invent a
reading, and for a sensor calculated from others the fix belongs in what it is
calculated from. A bulk correction over a range leaves them as they are.

Below it, the entity list shows everything with recorded history. Filter by
entity ID, or by type (Measurement/Counter/Unknown — see [Counter and energy
sensors](#counter-and-energy-sensors) below for what that means), and sort by
entity, last updated, or how many corrections it already has. An entity that was
removed from Home Assistant keeps its last reading in the list, marked **removed**,
and its last-updated time is when it was removed. On a sensor's
own page, the sidebar (the **Sensors** button on a phone) moves to another one, and
**All sensors and problems** at its top leads back to the first screen.

![A sensor opened under its row, with suspect readings marked in red](https://raw.githubusercontent.com/whatsinabyte/ha-history-repair/main/screenshots/sensor-desktop-light.png)

**Look at the data.** Pick a range with the buttons — 24 hours, 7 days, or 30 days — or zoom
between them: spread or pinch two fingers on the graph (or pinch on a
trackpad), from five minutes up to 30 days. When you came from a listed
problem and have moved away from its hour, **Back to the listed hour** returns
to it. The graph
plots the recorded values. A point that's already been corrected is drawn
larger and in a different colour; hovering it shows both the corrected and the
original value. When one impossible value would flatten everything else, it is
drawn as a triangle on the edge of the graph instead; **Show full scale** puts
it back where it is.

**Or let the app point one out.** Under the graph, **Suspects** lists the
likely errors, worst first, each with a proposed replacement taken from the
readings around it. **Fix** opens it with that value filled in, or, when
wildly wrong readings sit next to each other, selects the whole stretch (see
[Correcting a whole range at once](#correcting-a-whole-range-at-once)). Saving
moves on to the next one. The **Suspects shown** slider, from **Fewer** to **More**, sets the most that are
listed (5, 10, 20, 50 or 100). The list always holds the worst ones, and a
line under it says how many more there are. A sensor with nothing unusual lists
fewer than you ask for. The slider does not change the problem list on the first
screen. A sensor that changes quickly by nature (solar power under passing
clouds) will list ordinary readings too, so there you can have far more than 100. Nothing changes until you save.

On a phone, the explanations about counters and statistics sit behind the **ⓘ**
buttons, and the suspects slider and full scale behind **⚙**. Reason and note are under
**Reason and note** in the correction form.

![The correction panel](https://raw.githubusercontent.com/whatsinabyte/ha-history-repair/main/screenshots/correct-desktop-light.png)

**Correct the point.** Use **Fix**, or click any reading on the graph, suspect or not. The panel shows when it
was recorded and what it currently reads. Enter the right value (a decimal comma is
fine; it is saved as a point; digits, a sign, a point and an exponent only, up to 1e15), pick why the
original was wrong, and add a note if you like:

| Reason | Use when |
|---|---|
| Spike | An implausible jump with no physical cause |
| Bad communication | A network dropout or integration failure |
| Out of range | A physically impossible reading |
| Frozen | The sensor stuck at one value |
| Uncertain | You're not sure why |

These are for your own records — they don't change how the correction is
applied.

For a counter or energy sensor, the panel also shows how many statistics
rows the correction will rewrite before you can save — see [Counter and
energy sensors](#counter-and-energy-sensors) for why that number can be
large.

**Save.** The original value is recorded first, then the new one is written
— both in a single database transaction, so nothing is left half-applied if
something goes wrong partway through.

### If saving fails

**"This value changed since you loaded it."** The recorder wrote to that row
between you opening the graph and pressing save. Reload and try again —
you're seeing this instead of your correction silently landing on a value you
never actually looked at.

**"The recorder is currently holding this row."** Home Assistant was writing
to the database at that exact moment. Wait a second and retry.

---

## Correcting a whole range at once

Several bad readings in a row — a WiFi outage that produced a dozen of them,
not just one — don't need correcting individually. There are three ways to
select them:

- **Fix** on a suspect selects the wildly wrong readings touching it.
- Click one reading, then **Select more readings**.
- Click **Correct a range** and drag across the stretch of the graph.

The graph enlarges the selection when it opens. **From (left edge)** and **To (right
edge)** show the first and last reading; move either one by 1 (**‹ ›**) or 10
(**« »**) readings, so there is no need to aim on the graph. The graph stays
where it is while you do, so the highlighted stretch grows or shrinks from the edge
you pushed, and it moves only when an edge would otherwise leave the graph. The
heading says how many readings are selected and how much time they cover. Check the highlighted stretch before saving: a long
or unusual one may not be picked up in full.

The panel shows how many readings are selected (and how many are already
corrected and will be left alone), and lets you choose how to fill them:

- **Interpolate** draws a straight line between the last good reading before
  the range and the first good one after it, and places each corrected
  reading on that line. Use it for anything that varies continuously —
  temperature, humidity, pressure.
- **One value** replaces every reading in the range with the same number.
  Use it when the sensor was stuck, or repeatedly reporting one specific
  implausible value.

Every reading still gets its own entry in the corrections list and can be
restored individually — a bulk correction is a fast way to make many
corrections, not one correction covering many rows.

Interpolation is refused if the range doesn't have a numeric reading on both
sides to draw a line between; pick a narrower range, or use one value
instead.

---

## Undoing a correction

![The Corrections page](https://raw.githubusercontent.com/whatsinabyte/ha-history-repair/main/screenshots/audit-desktop-light.png)

Every correction can be undone, from the corrections list or from the point
itself on the graph. Restore puts the original value back and marks the
correction as restored — it stays in the list as a record rather than
disappearing.

On the **Corrections** page, tick the corrections to undo and press **Restore
selected**. Readings saved together, such as a range, share one tick box;
**Show** lists them so you can pick some. The filter narrows the list by sensor,
reason, note, date or value, and **Select all filtered** then ticks just what it
shows (ticks on rows the filter hides are dropped). The page lists the newest
500 corrections. A correction that can no longer be restored is left as it is
and reported, without holding back the others.

Restore refuses if the row no longer holds what this app wrote there.
That usually means a Home Assistant backup was restored from before the
correction was made — refusing is deliberate, since putting the "original"
back would overwrite whatever's actually in that row now, which isn't what
you asked for.

### Keeping your audit trail honest

Restoring an old backup can leave a correction in your audit list pointing
at a database row that no longer agrees with it, or no longer exists — an
**orphaned correction**. The app checks for this and shows a banner when
it finds one, with a dismiss button once you've looked into it. If you have
an MQTT broker, the same check drives the `needs_review` sensor mentioned
above, so you'd know even without opening the app.

### Exporting the audit trail

The corrections list has an **Export CSV** button, for a record outside the
app — your own change log, or to hand to someone else. It exports whatever
the list is currently showing: tick **Hide restored** before exporting, and
the CSV reflects that same filter.

---

## What gets corrected, and why it matters

Home Assistant stores a sensor's data in three places, and an outlier lands
in all three:

| Where | Corrected? | What reads it |
|---|---|---|
| `states` | **Yes** | History graph cards, ApexCharts, the logbook |
| `statistics_short_term` | **Yes** | Statistics graph cards, short ranges |
| `statistics` | **Yes** | Statistics graph cards, long ranges, the **energy dashboard** |

The statistics tables don't store your raw readings — they store 5-minute and
hourly summaries of them. When a reading changes, its summaries have to
change too, and this app recalculates them exactly the way Home Assistant
itself does: the 5-minute average weights each reading by how long it was in
effect, and the hourly figures summarise the 5-minute ones. Editing the
database by hand — the usual workaround before a tool like this existed —
only ever reaches the first table, leaving the other two quietly wrong.

**You may need to restart Home Assistant afterwards.** It also keeps
statistics in memory. The database is corrected immediately, but a
statistics card or the energy dashboard may keep showing the old value until
Home Assistant reloads them — the app tries to refresh this automatically
where it can, but a restart is the reliable fallback if a stale value
lingers. History graph cards are unaffected and update immediately.

**Corrections older than ten days** touch the hourly statistics only — Home
Assistant deletes the 5-minute figures after ten days but keeps the hourly
ones forever. There's no 5-minute row left to update in that case; nothing
is lost, and the app handles it automatically.

### Graphing further back than your raw history goes

Ask for a longer range than your recorder keeps raw readings for (10 days by
default), and the graph says where the readings end. **Show hourly averages**
continues it with Home Assistant's long-term statistics, which are never
purged, drawn in a different colour. They are for context only: an hourly
average has no one true value to put back, and the readings behind it are gone,
so those points can't be corrected.

## Counter and energy sensors

Sensors that accumulate a total — energy, gas, and water meters — are
corrected too, but differently: their statistics carry a running total, so
fixing one reading means recalculating every total that came after it, all
the way to the present.

This app calls a sensor a "Counter" specifically when Home Assistant has
recorded a **Sum** statistic for it — the same "Sum" column shown on
Developer Tools → Statistics. A sensor can have Mean/Min/Max statistics
without ever having a Sum (a temperature, or a calculated value like a
coefficient of performance) — those are shown as "Measurement" instead, and
correcting one only touches that single reading, with no running total to
rewrite and no acknowledgement needed.

A sensor that changed its unit (from kWh to Wh, say) keeps its statistics in
one unit, and readings are converted to it when totals are recalculated. The
graph and the correction panel still show each reading as it was recorded, so
type a new value in the same unit as the readings around it.

**Before you save, the panel shows the scope** — how many statistics rows
the correction will rewrite — and asks you to tick a box confirming you
understand before it lets you proceed. For a reading from months ago on a
long-running meter, that can be thousands of rows; it's still one atomic
transaction, and still fully reversible.

**Sensors calculated from each other** are listed under **The chain for this
hour**: what each one did in that hour, so you can see where a jump starts.
For the
listed hour it also suggests where the jump starts, by comparing the sizes and
whether the power readings could have added that much; check it before acting.
Home Assistant never recalculates history down a chain, so repair each sensor
that shows the fault, starting at the highest. Template sensors and automations
don't record what they read, so a chain stops there.

**A total can be wrong while every reading is right.** Open the
problem, or tap another bar in the graph of the change per hour, type what that
hour should have added, and choose **Adjust this total**. Home Assistant makes
the change, to that hour and every later total, so this needs its API. Undo it
under **Total adjustments** on the Corrections page. A later correction of a
reading keeps it: only the corrected slot, the slots its reading was held for, and the next are worked out again.

**Undoing a counter correction** puts the original reading back and
recalculates the running total again from there, rather than replaying
stored numbers — there could be far too many to store. The result is
identical to what was there before.

Counters can be corrected in a range too, the same way as any other sensor —
the recalculation happens for each reading in the range, in the order it
occurred, so the totals come out the same as correcting them one at a time.

## Sensors without Home Assistant statistics

Not every sensor gets a statistics summary from Home Assistant — some report
values without ever being assigned a `state_class`. These are still fully
correctable: without a statistics table entry, there's simply nothing beyond
the reading itself to keep in sync, so a correction here changes only the
state value. The app tells you this at the point of correcting one.

## What this app does not correct

### Very recent values

Correcting a sensor's *current* reading won't update its entity card until
the device next reports — Home Assistant holds the current state in memory,
separately from the database. History graphs are unaffected and update
immediately.

### Attributes

A few integrations — notably the SQL sensor — store a full-precision number
in the state's attributes alongside a rounded one in the state itself. This
app corrects the state, not the attributes. If a custom card reads that
attribute directly, it keeps showing the old number. Standard MQTT, Modbus,
Z-Wave, and Nibe sensors are unaffected.

---

## Security

Reachable only through Home Assistant's own login, admin-only, no port
published on your network — anything that could reach this app could
rewrite your recorder database. Your database password is stored encrypted
by the Supervisor and never shown back to you. Every correction records
which Home Assistant user made it.

SQLite mode requires read-write access to your whole configuration
directory, for the reason explained under [Before you start](#before-you-start).
If you use `mariadb` or `postgres` mode and want this app to hold no
filesystem access beyond its own directory, that's only achievable by
building it yourself with the grant removed from `config.yaml` — there's no
in-UI way to relinquish it.

---

## Container installs (docker-compose)

Everything above assumes HAOS or Supervised, where this runs as an app
behind Supervisor Ingress. Running Home Assistant as a plain Docker container
instead? Use `docker-compose.yml` at the root of this repository rather than
installing it as an app — there's no Supervisor in that setup to build or
run apps.

Read the comments at the top of that file before running it: without Ingress
there's no built-in authentication, so the port binds to `127.0.0.1` only by
default, and corrections are attributed to "unknown" rather than a real
username. Point `HR_DB_HOST` at your existing database container (or switch
to `HR_DB_TYPE: sqlite` and mount your Home Assistant config directory), then
`docker compose up -d` and browse to `http://127.0.0.1:8099/`.

---

## Troubleshooting

**"Recorder schema N is too old."** Your Home Assistant predates version
2022.4, when the database layout this app relies on was introduced.
Update Home Assistant.

**"The database user lacks the UPDATE privilege."** (`mariadb`/`postgres`
mode.) Grant it in your database app's configuration — the official
MariaDB app grants all privileges by default, so this usually means an
explicit privilege list was set somewhere.

**"The app cannot write to '...'"** (`sqlite` mode.) `db_path` doesn't
point at a writable file. Check it matches where your installation actually
keeps `home-assistant_v2.db` — the default is almost always correct — and
that nothing else has the file open exclusively.

**"Could not read the recorder schema version."** The app connected, but
the database doesn't look like a Home Assistant recorder database. Check
`db_path` in `sqlite` mode, or `db_name` in `mariadb`/`postgres` mode.

**Cannot connect at all.** In `mariadb`/`postgres` mode, check `db_host` and
`db_port`, and that your database app is actually running; if your
database is outside Home Assistant, make sure it accepts connections from
this app's container. In `sqlite` mode, check that `db_path` exists.
