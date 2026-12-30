/* History viewer and correction panel.

   The graph plots raw states rows. Already-corrected points are drawn larger
   and in the accent colour so a user can see at a glance what has been
   changed, and clicking any point opens the correction panel for it. */

(() => {
  const entity = window.HR_ENTITY;
  const correctable = window.HR_CORRECTABLE;

  const canvas = document.getElementById('chart');
  const rangeSelect = document.getElementById('range');
  const rangePrev = document.getElementById('range-prev');
  const rangeNext = document.getElementById('range-next');
  const rangeWindow = document.getElementById('range-window');
  const sensitivitySlider = document.getElementById('sensitivity');
  const rangeButtons = [...document.querySelectorAll('#range-buttons button')];
  const zoomChip = document.getElementById('zoom-chip');
  const toListed = document.getElementById('to-listed');
  const pointCount = document.getElementById('point-count');
  const truncationNotice = document.getElementById('truncation-notice');
  const backfillNotice = document.getElementById('backfill-notice');
  const backfillText = document.getElementById('backfill-text');
  const backfillToggle = document.getElementById('backfill-toggle');
  /* Hourly averages stand in for purged readings. Nothing in them can be
     corrected, so they are drawn only on request. */
  let showAverages = false;
  const emptyNotice = document.getElementById('empty-notice');
  const chartLoading = document.getElementById('chart-loading');
  const fullScale = document.getElementById('full-scale');
  const fullScaleRow = document.getElementById('full-scale-row');
  const fullScaleLabel = document.getElementById('full-scale-label');
  const isCounter = window.HR_IS_COUNTER;
  const panel = document.getElementById('panel');
  const extendButton = document.getElementById('p-extend');

  const chartWrap = document.getElementById('chart-wrap');
  const selectionOverlay = document.getElementById('selection-overlay');
  const bulkToggle = document.getElementById('bulk-toggle');
  const chartHint = document.getElementById('chart-hint');
  const bulkPanel = document.getElementById('bulk-panel');

  const bulkFields = {
    start: document.getElementById('bulk-start'),
    end: document.getElementById('bulk-end'),
    total: document.getElementById('bulk-total'),
    span: document.getElementById('bulk-span'),
    skipRow: document.getElementById('bulk-skip-row'),
    skip: document.getElementById('bulk-skip'),
    form: document.getElementById('bulk-form'),
    strategy: document.getElementById('bulk-strategy'),
    valueField: document.getElementById('bulk-value-field'),
    value: document.getElementById('bulk-value'),
    why: document.getElementById('bulk-why'),
    interpolateNotice: document.getElementById('bulk-interpolate-notice'),
    quality: document.getElementById('bulk-quality'),
    note: document.getElementById('bulk-note'),
    cascadeWarning: document.getElementById('bulk-cascade-warning'),
    cascadeAckRow: document.getElementById('bulk-cascade-ack-row'),
    cascadeAck: document.getElementById('bulk-cascade-ack'),
    save: document.getElementById('bulk-save'),
  };

  const fields = {
    time: document.getElementById('p-time'),
    value: document.getElementById('p-value'),
    orig: document.getElementById('p-orig'),
    origRow: document.getElementById('p-orig-row'),
    corrected: document.getElementById('p-corrected'),
    form: document.getElementById('p-form'),
    newValue: document.getElementById('p-new'),
    quality: document.getElementById('p-quality'),
    note: document.getElementById('p-note'),
    save: document.getElementById('p-save'),
    restore: document.getElementById('p-restore'),
    currentWarning: document.getElementById('p-current-warning'),
    cascadeWarning: document.getElementById('p-cascade-warning'),
    cascadeAckRow: document.getElementById('p-cascade-ack-row'),
    cascadeAck: document.getElementById('p-cascade-ack'),
    notANumber: document.getElementById('p-not-a-number'),
  };

  let chart = null;
  let points = [];
  let selected = null;
  /* Worst first, as the server ranked them for the loaded range. */
  let suspects = [];
  /* How many the server was asked for, and how many there were in all. */
  let suspectTotal = 0;
  /* Set while working down the list, so saving moves on to the next one. */
  let walkingSuspects = false;
  /* The slider's positions: the most suspects to list. */
  const SUSPECT_COUNTS = [5, 10, 20, 50, 100];
  const suspectCount = () => SUSPECT_COUNTS[Number(sensitivitySlider.value)] || 10;
  /* Above this many readings in view the line is thinned: per slice of time the
     first, last, lowest and highest are drawn. Every reading stays in `points`,
     for the suspects, the steppers and the corrections. */
  const DRAWN_MAX = 3000;
  const SLICES = 700;
  let thinned = false;
  const suspectSection = document.getElementById('suspects');
  const suspectList = document.getElementById('suspect-list');
  const suspectsEmpty = document.getElementById('suspects-empty');
  const suspectsNote = document.getElementById('suspects-note');
  let bulkMode = false;
  let dragStartX = null;
  let bulkRange = null; /* { startTs, endTs } once a drag completes */

  const style = getComputedStyle(document.body);
  const accent = style.getPropertyValue('--accent').trim() || '#03a9f4';
  const textDim = style.getPropertyValue('--text-dim').trim() || '#727272';
  const warn = style.getPropertyValue('--warn').trim() || '#e65100';
  const border = style.getPropertyValue('--border').trim() || '#e0e0e0';
  const danger = style.getPropertyValue('--danger').trim() || '#db4437';
  const is12Hour = window.HR_TIME_FORMAT === '12';

  /* A point backfilled from Home Assistant's long-term statistics rather
     than read from states directly — see docs/long-term-statistics-graph-design.md
     and hr_statistics.backfill_from_statistics. Deliberately signalled two
     ways at once rather than one: the coarser, hourly-only spacing would
     likely give it away on its own, but a colour change (textDim, applied to
     both the line segment and the point marker below) is unambiguous even
     before a viewer has consciously registered the point density changing. */
  function isBackfilled(raw) {
    return Boolean(raw && raw.source === 'statistics');
  }

  const BACKFILL_EXPLANATION =
    'This is an hourly average from Home Assistant long-term statistics, '
    + 'not a single reading — the original state row has already been purged, '
    + 'and an average has no one true value to restore even if it looked wrong. '
    + 'It can be viewed here but not corrected.';

  /* A corrected point is shown as a hollow accent-coloured dot regardless of
     whether it would also be flagged as a candidate — it has already been
     dealt with. An un-corrected candidate is drawn larger and in red, so a
     user scanning the graph finds it before reading any tooltip. A
     backfilled point is never corrected or a candidate (the backend never
     marks one as either), so those checks are safe to skip for it. */
  function pointStyle(raw) {
    /* Off the clipped scale: a triangle on the edge, pointing the way the real
       value lies, so it stays visible and clickable. */
    if (raw && raw.clipped) {
      return {
        radius: 7, background: danger, border: danger, borderWidth: 1,
        shape: 'triangle', rotation: raw.clipped > 0 ? 0 : 180,
      };
    }
    if (isBackfilled(raw)) {
      return { radius: 2, background: '#ffffff', border: textDim, borderWidth: 1 };
    }
    if (raw && raw.corrected) {
      return { radius: 5, background: '#ffffff', border: accent, borderWidth: 2 };
    }
    if (raw && raw.candidate) {
      return { radius: 6, background: danger, border: danger, borderWidth: 1 };
    }
    return { radius: 2, background: accent, border: accent, borderWidth: 1 };
  }

  /* The y-axis bounds that show the ordinary readings, or null when nothing
     lies far enough outside them to be worth clipping. The outermost 2% at
     each end is left out of the estimate, so a run of bad readings cannot set
     the scale it is supposed to be measured against. */
  function ordinaryRange(values) {
    if (values.length < 10) return null;
    const sorted = [...values].sort((a, b) => a - b);
    const cut = Math.max(1, Math.floor(sorted.length * 0.02));
    const low = sorted[cut];
    const high = sorted[sorted.length - 1 - cut];
    const span = high - low || Math.abs(high) * 0.1 || 1;
    if (sorted[0] >= low - span && sorted[sorted.length - 1] <= high + span) return null;
    return { min: low - span * 0.25, max: high + span * 0.25 };
  }

  function renderSuspects() {
    if (!suspectSection) return;
    /* Kept in place for a range with nothing in it: hiding it shortens the page,
       and the browser then moves a reader who had scrolled down to the top. */
    suspectSection.hidden = false;
    suspectsEmpty.hidden = suspects.length > 0;
    const unit = entity.unit ? ` ${entity.unit}` : '';
    suspectList.replaceChildren(...suspects.map((s) => {
      const item = document.createElement('li');
      item.innerHTML = `<span class="suspect-time">${HC.escape(HC.formatTime(s.ts))}</span>`
        + `<span class="mono">${s.count > 1 ? `${s.count} readings, up to ` : ''}`
        + `<strong>${HC.escape(s.value)}</strong>`
        + ` &rarr; ${HC.escape(s.suggested)}${HC.escape(unit)}</span>`
        + '<button type="button">Fix</button>';
      item.querySelector('button').addEventListener('click', () => fixSuspect(s));
      return item;
    }));
    suspectsNote.hidden = suspectTotal <= suspects.length;
    suspectsNote.textContent = `The worst ${suspects.length} of ${suspectTotal}. `
      + 'Move the slider toward More to list more.';
  }

  /* Tells a wild value from an ordinary one around a given reading. Judged
     over far more readings than the detector's own window, so that a long bad
     stretch cannot pass itself off as normal. Returns null where the readings
     are too flat to say. */
  const NEARBY = 100;
  const median = (sorted) => sorted[Math.floor(sorted.length / 2)];
  function wildAround(index) {
    const values = points.slice(Math.max(0, index - NEARBY), index + NEARBY + 1)
      .filter((p) => p.numeric_value !== null)
      .map((p) => p.numeric_value)
      .sort((a, b) => a - b);
    const middle = median(values);
    const spread = median(values.map((v) => Math.abs(v - middle)).sort((a, b) => a - b));
    return spread > 0 ? (value) => Math.abs(value - middle) > 8 * spread : null;
  }

  const usable = (p) => Boolean(p) && p.numeric_value !== null && !p.correction_id
    && p.source !== 'statistics';

  /* A sensor that goes wrong tends to stay wrong for a while: from one wild
     reading, take in the wild ones touching it. */
  function badRun(index) {
    const wild = wildAround(index);
    const alsoBad = (p) => usable(p) && wild(p.numeric_value);
    let first = index;
    let last = index;
    if (wild && alsoBad(points[index])) {
      while (alsoBad(points[first - 1])) first -= 1;
      while (alsoBad(points[last + 1])) last += 1;
    }
    return [first, last];
  }

  /* A proposal that is itself wild is replaced by the nearest sound reading. */
  function soundProposal(suspect) {
    const index = points.findIndex((p) => p.ts === suspect.ts);
    const wild = index < 0 ? null : wildAround(index);
    if (!wild || !wild(Number(suspect.suggested))) return suspect;
    for (let step = 1; step < points.length; step += 1) {
      const found = [points[index - step], points[index + step]]
        .find((p) => usable(p) && !wild(p.numeric_value));
      if (found) return { ...suspect, suggested: found.value };
    }
    return suspect;
  }

  /* Readings drawn off the edge of the graph are wrong-looking by definition,
     whatever the detector made of them: it compares each with its few
     neighbours, so a long stretch can pass as normal. One entry a stretch. */
  function offScaleStretches() {
    const range = ordinaryRange(
      points.filter((p) => p.numeric_value !== null).map((p) => p.numeric_value),
    );
    if (!range) return [];
    const off = (p) => usable(p) && (p.numeric_value > range.max || p.numeric_value < range.min);
    const sound = (p) => usable(p) && !off(p);
    const departure = (p) => Math.max(p.numeric_value - range.max, range.min - p.numeric_value);
    const stretches = [];
    let open = null;
    points.forEach((p, i) => {
      if (off(p)) {
        if (!open) {
          open = { first: i, count: 0, worst: p };
          stretches.push(open);
        }
        open.last = i;
        open.count += 1;
        if (departure(p) > departure(open.worst)) open.worst = p;
      } else if (p.numeric_value !== null) {
        open = null;
      }
    });
    return stretches.map((t) => {
      let before = t.first - 1;
      while (before >= 0 && !sound(points[before])) before -= 1;
      let after = t.last + 1;
      while (after < points.length && !sound(points[after])) after += 1;
      const near = points[before] || points[after];
      return near && {
        ts: points[t.first].ts,
        until: points[t.last].ts,
        count: t.count,
        value: t.worst.value,
        suggested: near.value,
        departure: departure(t.worst),
      };
    }).filter(Boolean).sort((a, b) => b.departure - a.departure);
  }

  function fixSuspect(suspect) {
    walkingSuspects = true;
    const index = points.findIndex((p) => p.ts === suspect.ts);
    if (index < 0) return;
    const [first, last] = suspect.count > 1
      ? [index, points.findIndex((p) => p.ts === suspect.until)] : badRun(index);
    if (correctable && first !== last) {
      openRange(first, last);
    } else {
      select(points[index]);
    }
  }

  function drawnIndices(from, to, marked) {
    let first = 0;
    let last = points.length - 1;
    if (from !== undefined) {
      // One reading beyond each edge, so the line runs off the graph.
      while (first < last && points[first + 1].ts * 1000 < from) first += 1;
      while (last > first && points[last - 1].ts * 1000 > to) last -= 1;
    }
    const all = [];
    for (let i = first; i <= last; i += 1) all.push(i);
    thinned = all.length > DRAWN_MAX;
    if (!thinned) return all;

    const width = (points[last].ts - points[first].ts) / SLICES || 1;
    const keep = new Set();
    const chosen = selected ? points.indexOf(selected) : -1;
    let slice = null;
    const close = () => {
      if (slice) [slice.first, slice.last, slice.low, slice.high].forEach((i) => keep.add(i));
    };
    all.forEach((i) => {
      const p = points[i];
      const at = Math.floor((p.ts - points[first].ts) / width);
      if (!slice || slice.at !== at) {
        close();
        slice = { at, first: i, last: i, low: i, high: i };
      }
      slice.last = i;
      const value = p.numeric_value;
      if (value !== null) {
        const low = points[slice.low].numeric_value;
        const high = points[slice.high].numeric_value;
        if (low === null || value < low) slice.low = i;
        if (high === null || value > high) slice.high = i;
      }
      if (p.correction_id || marked.has(p.ts) || i === chosen) keep.add(i);
    });
    close();
    return [...keep].sort((a, b) => a - b);
  }

  function drawPoints() {
    const numeric = points.filter((p) => p.numeric_value !== null).map((p) => p.numeric_value);
    const range = ordinaryRange(numeric);
    const bounds = fullScale.checked ? null : range;
    // Red is kept for what the list shows: marking every unusual reading
    // turned a volatile entity's whole graph red.
    const marked = new Set(
      suspects.map((s) => s.ts),
    );
    let offScale = 0;
    const from = chart.options.scales.x.min;
    const to = chart.options.scales.x.max;
    const drawn = drawnIndices(from, to, marked);
    chart.data.datasets[0].data = drawn.map((i) => {
      const p = points[i];
      let y = p.numeric_value;
      let clipped = 0;
      if (bounds && y !== null && (y > bounds.max || y < bounds.min)) {
        clipped = y > bounds.max ? 1 : -1;
        y = clipped > 0 ? bounds.max : bounds.min;
        offScale += 1;
      }
      return {
        i,
        x: p.ts * 1000,
        y,
        value: p.numeric_value,
        clipped,
        corrected: Boolean(p.correction_id),
        original: p.original_value,
        candidate: marked.has(p.ts),
        source: p.source,
      };
    });
    // Over more than two days the ticks are calendar days, not times of day.
    const whole = points.length ? points[points.length - 1].ts - points[0].ts : 0;
    const span = from === undefined ? whole : (to - from) / 1000;
    chart.options.scales.x.time.minUnit = span > 2 * 86400 ? 'day' : 'millisecond';
    chart.options.scales.y.min = bounds ? bounds.min : undefined;
    chart.options.scales.y.max = bounds ? bounds.max : undefined;
    fullScaleRow.hidden = !range;
    fullScaleLabel.textContent = offScale
      ? `Show full scale (${offScale} off the graph)` : 'Show full scale';
    chart.data.datasets[1].data = points
      .map((p, i) => ({ p, i }))
      .filter(({ p }) => p.numeric_value === null && p.source === 'state')
      .map(({ p, i }) => ({ i, x: p.ts * 1000, y: 0.04, text: p.value }));
    chart.update();
  }

  function buildChart() {
    chart = new Chart(canvas.getContext('2d'), {
      type: 'line',
      plugins: [problemMarker],
      data: {
        datasets: [{
          label: entity.friendly_name || entity.entity_id,
          data: [],
          yAxisID: 'y',
          borderColor: accent,
          backgroundColor: accent,
          borderWidth: 1.5,
          tension: 0,
          spanGaps: true,
          // A line segment sits between two points; if either end is
          // backfilled, the segment connecting into it is drawn in the same
          // muted colour as the point itself, not the normal accent — the
          // colour change has to reach the line, not only the dots, to be
          // unambiguous at a glance.
          segment: {
            borderColor: (ctx) =>
              (isBackfilled(ctx.p0.raw) || isBackfilled(ctx.p1.raw)) ? textDim : accent,
          },
          pointRadius: (ctx) => pointStyle(ctx.raw).radius,
          pointHoverRadius: 8,
          pointBackgroundColor: (ctx) => pointStyle(ctx.raw).background,
          pointBorderColor: (ctx) => pointStyle(ctx.raw).border,
          pointBorderWidth: (ctx) => pointStyle(ctx.raw).borderWidth,
          pointStyle: (ctx) => pointStyle(ctx.raw).shape || 'circle',
          pointRotation: (ctx) => pointStyle(ctx.raw).rotation || 0,
          // Lets a marker sitting exactly on the clipped edge draw whole.
          clip: 10,
        }, {
          /* Readings of 'unavailable' or 'unknown': not numbers, so not on the value
             scale. Drawn along the bottom edge, on a scale of their own, so they are
             seen and can be hovered, and never mistaken for a reading. */
          label: 'Unavailable or unknown',
          data: [],
          yAxisID: 'marks',
          showLine: false,
          pointStyle: 'rectRot',
          pointRadius: 6,
          pointHoverRadius: 9,
          pointBackgroundColor: 'transparent',
          pointBorderColor: textDim,
          pointBorderWidth: 2,
          clip: 10,
        }],
      },
      options: {
        maintainAspectRatio: false,
        parsing: false,
        normalized: true,
        // Chart.js's default ~1000ms entrance animation re-runs on every
        // range change and every ← / → page, not just the first load — pure
        // visual delay on a graph a user may flip through several times in
        // a row, and worse than cosmetic: hit-testing happens against
        // wherever a point currently is mid-animation, so tapping a point
        // right after the data changes could land on empty space or the
        // wrong point on a slower device, before it settles.
        animation: false,
        // The panel opening narrows the graph; the highlight has to follow.
        onResize: () => requestAnimationFrame(drawSelection),
        // Only for Chart.js's own y-axis tick number formatting (thousand
        // separators etc.) — the date/time axis below deliberately does NOT
        // depend on this. See the comment there for why.
        locale: navigator.language,
        interaction: { mode: 'nearest', intersect: false, axis: 'xy' },
        onClick: (event, elements) => {
          if (bulkMode || !elements.length) return;
          const hit = elements[0];
          const point = points[chart.data.datasets[hit.datasetIndex].data[hit.index].i];
          if (point.source === 'statistics') {
            HC.toast(BACKFILL_EXPLANATION, '', 8000);
            return;
          }
          walkingSuspects = false;
          select(point);
        },
        scales: {
          x: {
            type: 'time',
            // A date under the first time of each day. Done here because
            // only now is it known which ticks were kept.
            afterUpdate(scale) {
              let previous = '';
              scale.ticks.forEach((tick) => {
                if (!Array.isArray(tick.label)) return;
                const day = luxon.DateTime.fromMillis(tick.value).toFormat('d MMM');
                tick.label = [tick.label[0], day === previous ? '' : day];
                previous = day;
              });
            },
            time: {
              // Fixed literal tokens, not locale-aware macros: relying on the
              // ambient locale (whether via luxon's default or an explicit
              // `locale` option sourced from navigator.language) was tried
              // and rendered US-style 12-hour dates inside Home Assistant's
              // own Ingress panel for a viewer whose system was actually set
              // to 24-hour, day-month-year — the browser/WebView's own
              // default locale is not a reliable stand-in for the viewer's
              // real preference. The date part stays fixed; 12 vs 24-hour is
              // the one part a viewer might genuinely want either way, so
              // that alone comes from the time_format add-on option.
              tooltipFormat: is12Hour ? 'd MMM yyyy, h:mm:ss a' : 'd MMM yyyy, HH:mm:ss',
              // Every other date this add-on shows — the tooltip above,
              // HC.formatDate/formatTime, the correction panel — always
              // includes the year. The day/week axis ticks on a 7- or
              // 30-day graph did not ('d MMM' — "28 Aug" with no year), the
              // one place in the app a date appeared in a visibly different,
              // shorter shape than everywhere else.
              displayFormats: {
                minute: is12Hour ? 'h:mm a' : 'HH:mm',
                hour: is12Hour ? 'h:mm a' : 'HH:mm',
                day: 'd MMM yyyy',
                week: 'd MMM yyyy',
                month: 'MMM yyyy',
              },
            },
            ticks: {
              color: textDim,
              maxRotation: 0,
              autoSkip: true,
              // Chart.js's own default (3px) measures gaps too tightly for
              // this axis's actual label text ("28 Aug 2026" etc., wider
              // than the short "28 Aug" Chart.js sizes its default padding
              // for) — measured directly against the real rendered chart:
              // adjacent labels overlapped by up to 14px on an iPhone-width
              // viewport, at every width from 320 to 430px, worst on wider
              // phones (more ticks survive, each one closer together). 30
              // gives a comfortable positive gap at every width tested,
              // while a real desktop view stays just as dense as before —
              // this only ever removes ticks that were already crowding
              // into their neighbour.
              autoSkipPadding: 30,
              /* Times alone do not say which day is meant: the first tick of
                 each day carries the date on a second line. */
              callback(label) {
                // Chart.js hands a custom callback the raw timestamp.
                const formatted = luxon.DateTime.fromMillis(label).toFormat(
                  this.options.time.displayFormats[this._unit]
                    || this.options.time.displayFormats.hour,
                );
                // Times of day get an empty second line for afterUpdate to
                // put the date on, so the axis leaves room for it.
                return this._unit === 'day' || this._unit === 'week' || this._unit === 'month'
                  ? formatted : [formatted, ''];
              },
            },
            grid: { color: border },
          },
          marks: { axis: 'y', display: false, min: 0, max: 1 },
          y: {
            title: entity.unit ? { display: true, text: entity.unit, color: textDim } : undefined,
            ticks: { color: textDim },
            grid: { color: border },
          },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const raw = ctx.raw;
                if (ctx.datasetIndex === 1) {
                  return [`${raw.text}`, 'Not a number, so there is nothing to correct'];
                }
                const unit = entity.unit ? ` ${entity.unit}` : '';
                if (isBackfilled(raw)) {
                  return [`Hourly average: ${raw.value}${unit}`, BACKFILL_EXPLANATION];
                }
                if (raw.corrected) {
                  return [
                    `Corrected: ${raw.value}${unit}`,
                    `Original: ${raw.original}${unit}`,
                  ];
                }
                if (raw.candidate) {
                  return [`${raw.value}${unit}`, 'Flagged as a possible outlier'];
                }
                return `${raw.value}${unit}`;
              },
            },
          },
        },
      },
    });
  }

  /* The right-hand edge of the visible window, in seconds. Paging with the
     ← / → buttons moves this back and forward by the current range's width;
     changing the range or letting new data arrive resets it to "now". */
  let windowEnd = Date.now() / 1000;
  /* The window's width in seconds after zooming; null while the dropdown
     decides it. */
  let zoomSpan = null;
  const MIN_SPAN = 300;
  const MAX_SPAN = 2592000;
  const windowSpan = () => zoomSpan || Number(rangeSelect.value);
  /* A link from the problem scan names an hour: open a day around it. */
  const at = Number(new URLSearchParams(window.location.search).get('at'));
  if (at) {
    windowEnd = Math.min(at + 43200, windowEnd);
    rangeSelect.value = '86400';
  }

  /* Shades the hour the problem scan named, on either graph. */
  const problemMarker = {
    id: 'problemMarker',
    beforeDatasetsDraw(target) {
      if (!at) return;
      const { ctx, chartArea, scales } = target;
      const left = scales.x.getPixelForValue(at * 1000);
      const right = scales.x.getPixelForValue((at + 3600) * 1000);
      if (right < chartArea.left || left > chartArea.right) return;
      const width = Math.max(right - left, 4);
      ctx.save();
      ctx.fillStyle = warn;
      ctx.globalAlpha = 0.25;
      ctx.fillRect(left, chartArea.top, width, chartArea.bottom - chartArea.top);
      ctx.globalAlpha = 1;
      ctx.textAlign = left > chartArea.right - 90 ? 'right' : 'left';
      ctx.textBaseline = 'top';
      ctx.fillText('\u25bc listed here', left, chartArea.top + 2);
      ctx.restore();
    },
  };

  let totalsChart = null;

  /* Back to the list the sensor was opened from, as it was left. */
  const closeEntity = document.getElementById('close-entity');
  closeEntity.addEventListener('click', (event) => {
    if (document.referrer && new URL(document.referrer).pathname === HC.url('')
        && window.history.length > 1) {
      event.preventDefault();
      window.history.back();
    }
  });

  /* Says why the scan listed this hour, and lets the user accept its level. */
  async function explainListing() {
    if (!at) return;
    const data = await HC.whileScanning(() => HC.get('api/problems'));
    const problem = data.problems.find((p) => p.entity_id === entity.entity_id && p.ts === at);
    if (!problem) return;
    const because = document.getElementById('listed-because');
    because.textContent = `Listed: ${problem.reason || 'unusual'}`;
    because.hidden = false;
    const button = document.getElementById('not-a-problem');
    button.hidden = false;
    button.addEventListener('click', async () => {
      const done = HC.busy(button, 'Saving…');
      try {
        await HC.post('api/accepted-levels', { entity_id: entity.entity_id, ts: at });
        HC.toast('Accepted. It will no longer be listed.', 'ok');
        window.location.href = HC.url('');
      } catch (err) {
        HC.toast(err.message, 'error');
        done();
      }
    });
  }
  explainListing().catch(() => {});

  /* What the sensors above and below this one did in the same hour, to show
     where a jump starts. */
  async function loadChain(hour) {
    const section = document.getElementById('chain');
    const data = await HC.get(
      `api/entities/${encodeURIComponent(entity.entity_id)}/chain?ts=${hour}`
    );
    section.hidden = data.chain.length === 0;
    const number = (v) => v.toLocaleString(undefined, { maximumFractionDigits: 2 });
    document.getElementById('chain-list').innerHTML = data.chain.map((link) => {
      const unit = link.unit ? ` ${HC.escape(link.unit)}` : '';
      let did = 'no statistics for this hour';
      if (link.change !== null) did = `changed by ${number(link.change)}${unit}`;
      else if (link.min !== null) did = `between ${number(link.min)} and ${number(link.max)}${unit}`;
      const name = HC.escape(link.friendly_name || link.entity_id);
      const href = HC.url(`entity/${encodeURIComponent(link.entity_id)}`) + `?at=${hour}`
        + (window.HR_EMBED ? '&embed=1' : '');
      const title = link.current
        ? `<strong>${name}</strong> (this sensor)`
        : `<a href="${href}">${name}</a>`;
      return `<li style="margin-left: ${link.depth * 16}px">${link.depth ? '&#8627; ' : ''}`
        + `${title}: <span class="muted">${did}</span></li>`;
    }).join('');

    /* Only for the hour the scan listed: any other has nothing to explain. */
    const advice = document.getElementById('chain-advice');
    advice.hidden = !data.advice || hour !== at;
    if (advice.hidden) return;
    const target = data.chain.find((link) => link.entity_id === data.advice.entity_id);
    const name = HC.escape(target.friendly_name || target.entity_id);
    const href = HC.url(`entity/${encodeURIComponent(target.entity_id)}`) + `?at=${hour}`
      + (window.HR_EMBED ? '&embed=1' : '');
    const who = target.current ? 'this sensor' : `<a href="${href}">${name}</a>`;
    advice.innerHTML = {
      starts_here: `Starts at ${who}. Repair it there, then the sensors below.`,
      check_readings: `${who} could account for this. Check its readings first.`,
      cannot_tell: `Reaches up to ${who}; nothing above it to compare with.`,
    }[data.advice.reason];
  }
  /* The hour whose total the form under the totals graph would change. */
  let adjusting = null;
  const adjustForm = document.getElementById('adjust-form');
  const adjustValue = document.getElementById('adjust-value');
  const adjustAck = document.getElementById('adjust-ack');
  const adjustSave = document.getElementById('adjust-save');
  const typedChange = () => adjustValue.value.trim().replace(',', '.');
  const syncAdjust = () => {
    adjustSave.disabled = !adjustAck.checked || typedChange() === ''
      || !Number.isFinite(Number(typedChange()));
  };

  function chooseHour(hour, unit) {
    adjustForm.hidden = !hour;
    /* Reloading the same hour keeps what has been typed. */
    const same = hour && adjusting && hour.ts === adjusting.ts && hour.change === adjusting.change;
    adjusting = hour;
    if (!hour || same) return;
    document.getElementById('adjust-label').textContent =
      `The hour from ${HC.formatTime(hour.ts)} should change by`
      + (unit ? ` (${unit})` : '');
    adjustValue.value = '';
    adjustAck.checked = false;
    syncAdjust();
  }

  if (adjustForm) {
    adjustValue.addEventListener('input', syncAdjust);
    adjustAck.addEventListener('change', syncAdjust);
    adjustForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const done = HC.busy(adjustSave, 'Adjusting…');
      try {
        const result = await HC.post(
          `api/entities/${encodeURIComponent(entity.entity_id)}/adjust-total`,
          {
            ts: adjusting.ts,
            expected_change: adjusting.change,
            new_change: typedChange(),
            acknowledged: adjustAck.checked,
          },
        );
        HC.toast(result.applied
          ? 'Total adjusted. Undo it on the Corrections page.'
          : 'Home Assistant accepted it; reload in a moment to see it.', 'ok');
        await load();
      } catch (err) {
        HC.toast(err.message, 'error');
      } finally {
        done();
        syncAdjust();
      }
    });
  }

  /* A counter's problem is a jump in its running total, which the readings
     cannot show: the graph of it goes first. */
  let totalsNumber = 0;
  async function loadTotals(start, end) {
    const section = document.getElementById('totals');
    if (!section || !at) return;
    const mine = ++totalsNumber;
    const data = await HC.get(
      `api/entities/${encodeURIComponent(entity.entity_id)}/totals?start=${start}&end=${end}`
    );
    if (mine !== totalsNumber) return; /* a newer request has taken over */
    const listed = data.changes.find((c) => c.ts === at);
    section.hidden = data.changes.length === 0;
    document.getElementById('readings-heading').hidden = section.hidden;
    if (section.hidden) return;
    const unit = data.unit ? ` ${data.unit}` : '';
    const number = (v) => v.toLocaleString(undefined, { maximumFractionDigits: 2 });
    const text = document.getElementById('totals-text');
    text.textContent = listed
      ? `The running total changes by ${number(listed.change)}${unit} `
        + `in the hour from ${HC.formatTime(at)}.`
      : 'The listed hour is outside this range, or has no total.';

    chooseHour(listed, data.unit);
    if (totalsChart) totalsChart.destroy();
    totalsChart = new Chart(document.getElementById('totals-chart').getContext('2d'), {
      type: 'bar',
      data: {
        datasets: [{
          data: data.changes.map((c) => ({ x: c.ts * 1000 + 1800000, y: c.change })),
          backgroundColor: data.changes.map((c) => (c.ts === at ? warn : accent)),
          barThickness: 6,
          minBarLength: 1,
        }],
      },
      options: {
        maintainAspectRatio: false,
        animation: false,
        locale: navigator.language,
        interaction: { mode: 'nearest', intersect: false, axis: 'x' },
        onClick: (event, elements) => {
          if (!elements.length) return;
          const hour = data.changes[elements[0].index];
          chooseHour(hour, data.unit);
          loadChain(hour.ts).catch((err) => HC.toast(err.message, 'error'));
        },
        scales: {
          x: {
            type: 'time',
            min: start * 1000,
            max: end * 1000,
            time: { displayFormats: { hour: 'HH:mm', day: 'd MMM' } },
            ticks: { maxRotation: 0 },
          },
          y: { title: { display: Boolean(data.unit), text: data.unit || '' } },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => HC.formatTime((items[0].raw.x - 1800000) / 1000),
              label: (ctx) => `${number(ctx.raw.y)}${unit}`,
            },
          },
        },
      },
      plugins: [problemMarker],
    });
  }

  function updateNavState() {
    const seconds = windowSpan();
    const start = windowEnd - seconds;
    const now = Date.now() / 1000;
    // A slack window rather than an exact equality check: "now" keeps moving
    // while the page sits open, so an exact match would drift stale within
    // seconds of loading and wrongly re-enable "later" on an unchanged view.
    // 30s, not 1s: windowEnd is captured once at click time, but this runs
    // again after an async fetch resolves — a slow request (or a loaded CI
    // runner) can easily put more than a second between the two, which
    // flipped this comparison and left "later" wrongly enabled under load
    // even though the view had not actually changed.
    rangeNext.disabled = windowEnd >= now - 30;
    rangeWindow.textContent = `${HC.formatDate(start)} – ${HC.formatDate(windowEnd)}`;
  }

  /* Each load is numbered. The slider is not disabled while a request is out, so
     a slow earlier answer could otherwise arrive after a later one and draw the
     graph, the suspects and the count for the wrong threshold. */
  let loadNumber = 0;

  async function load() {
    const number = ++loadNumber;
    // The open range refers to readings that are about to be replaced.
    closeRange();
    const seconds = windowSpan();
    const end = windowEnd;
    const start = end - seconds;
    const wanted = suspectCount();
    updateNavState();
    pointCount.textContent = 'Loading…';

    /* The chart itself does not clear while new data loads, so switching
       period (prev/next, the range dropdown) with a fast connection could
       otherwise look like nothing happened until the new data suddenly
       appears — this overlay makes "a request is in flight" impossible to
       miss, and the nav controls are disabled with it so a second click
       during that window cannot fire an overlapping request. */
    chartLoading.hidden = false;
    rangePrev.disabled = true;
    rangeNext.disabled = true;
    rangeSelect.disabled = true;
    syncRange();

    try {
      const data = await HC.get(
        `api/entities/${encodeURIComponent(entity.entity_id)}/states`
        + `?start=${start}&end=${end}&suspects=${wanted}`
      );
      if (number !== loadNumber) return; /* a newer load has taken over */
      /* Non-numeric states ('unknown', 'unavailable') cannot be plotted on the
         value scale. They are kept in `points` and marked along the bottom of the
         graph, where they can be hovered and opened, but not corrected. */
      points = showAverages ? data.points : data.points.filter((p) => p.source !== 'statistics');
      const stretches = correctable ? offScaleStretches() : [];
      const listed = (s) => stretches.some((t) => s.ts >= t.ts && s.ts <= t.until);
      suspects = stretches.concat(
        (data.suspects || []).filter((s) => !listed(s)).map(soundProposal),
      );
      suspectTotal = stretches.length + (data.suspect_total || 0);
      drawPoints();
      renderSuspects();
      await loadTotals(start, end);
      if (at) await loadChain(adjusting ? adjusting.ts : at);
      if (number !== loadNumber) return;

      const plottable = points.filter((p) => p.numeric_value !== null).length;
      const nonNumeric = points.length - plottable;
      const corrected = points.filter((p) => p.correction_id).length;
      const candidates = suspects.length;
      // A reading of "unknown" or "unavailable" (a dropout, an integration
      // restart) has no number to plot and is shown as a gap in the line
      // rather than a point — real, not a bug, but "19974 of 20000 points
      // plotted" alone does not say why the other 26 are missing.
      pointCount.textContent = `${plottable} of ${points.length} points plotted`
        + (nonNumeric
          ? ` (${nonNumeric} reading${nonNumeric === 1 ? '' : 's'} unavailable or unknown, `
            + 'marked along the bottom)'
          : '')
        + (candidates ? ` · ${candidates} suspect${candidates === 1 ? '' : 's'}` : '')
        + (corrected ? ` · ${corrected} corrected` : '')
        + (thinned ? ' · line thinned to fit' : '');

      /* An empty canvas is indistinguishable from a broken page. This happens
         for real whenever a sensor stopped reporting longer ago than the
         selected range, or once the recorder has purged that far back. */
      emptyNotice.hidden = data.points.length > 0;

      /* This range held more readings than one request returns, so the graph
         shows only its earliest part. Saying so matters more here than in a
         normal chart: a user hunting an outlier could otherwise conclude the
         later, unshown period was clean. */
      truncationNotice.hidden = !data.truncated;
      if (data.truncated) {
        truncationNotice.textContent =
          `Showing the newest ${data.limit.toLocaleString()} readings of this range. `
          + 'Choose a shorter range and page back to see older ones.';
      }

      /* Says why the graph starts where it does, or what the grey part is. */
      const averaged = data.points.some((p) => p.source === 'statistics');
      backfillNotice.hidden = !averaged;
      if (averaged) {
        const first = data.points.find((p) => p.source === 'state');
        const before = first ? ` before ${HC.formatDate(first.ts)}` : ' in this range';
        backfillText.textContent = showAverages
          ? `Grey: hourly averages${before}, view only.`
          : `No readings${before}.`;
        backfillToggle.textContent = showAverages ? 'Hide averages' : 'Show hourly averages';
        backfillToggle.setAttribute('aria-pressed', String(showAverages));
      }
    } catch (err) {
      if (number !== loadNumber) return;
      pointCount.textContent = '';
      HC.toast(err.message, 'error');
    } finally {
      if (number === loadNumber) {
        chartLoading.hidden = true;
        rangeSelect.disabled = false;
        // updateNavState() already disables range-next at the latest window —
        // re-enabling it unconditionally here would undo that.
        updateNavState();
        rangePrev.disabled = false;
        syncRange();
      }
    }
  }

  /* The single source of truth for whether Save may be clicked, computed
     fresh from all three inputs every time rather than toggled ad hoc from
     whichever one just changed. */
  function syncCascadeGate() {
    fields.save.disabled = isCounter && !fields.form.hidden && !fields.cascadeAck.checked;
  }

  /* Says which reading the form is about, and on a narrow screen brings the
     graph into the part the form does not cover. */
  function showOnGraph(point) {
    drawPoints(); /* so that the chosen reading is among those drawn */
    const wanted = points.indexOf(point);
    const index = chart.data.datasets[0].data.findIndex((d) => d.i === wanted);
    const mark = chart.data.datasets[1].data.findIndex((d) => d.i === wanted);
    if (index >= 0) chart.setActiveElements([{ datasetIndex: 0, index }]);
    else if (mark >= 0) chart.setActiveElements([{ datasetIndex: 1, index: mark }]);
    chart.update('none');
    if (window.matchMedia('(max-width: 900px)').matches) {
      chartWrap.scrollIntoView({ block: 'start' });
    }
  }

  function select(point) {
    if (!point) return;
    closeRange();
    selected = point;

    fields.time.textContent = HC.formatTime(point.ts);
    fields.value.textContent = point.value === null ? '—' : point.value;

    const isCorrected = Boolean(point.correction_id);
    fields.origRow.hidden = !isCorrected;
    fields.orig.textContent = point.original_value || '';
    fields.corrected.hidden = !isCorrected;

    /* A corrected point must be restored before it can be corrected again:
       re-correcting would otherwise record the previous correction as the
       "original" value and lose the real one. */
    const notANumber = point.numeric_value === null && point.source === 'state';
    fields.notANumber.hidden = !notANumber;
    fields.form.hidden = isCorrected || !correctable || notANumber;

    /* A suspect opens with the proposed replacement filled in; any other
       reading with its own value, to be edited. */
    const suspect = suspects.find((s) => s.ts === point.ts);
    const [first, last] = badRun(points.indexOf(point));
    extendButton.hidden = isCorrected || !correctable || notANumber;
    extendButton.textContent = first === last
      ? 'Select more readings' : `Select all ${last - first + 1} bad readings`;
    const unfilled = point.numeric_value === null ? '' : point.numeric_value;
    fields.newValue.value = suspect ? suspect.suggested : unfilled;
    commaHint(fields.newValue);
    fields.quality.value = suspect ? 'spike' : 'uncertain';
    fields.note.value = '';
    fields.currentWarning.hidden = point !== points[points.length - 1];

    /* A counter correction rewrites every running total after this point, so
       the user is shown the scope and has to acknowledge it before saving —
       an energy reading from months ago can reach through years of totals. */
    fields.cascadeWarning.hidden = true;
    fields.cascadeAckRow.hidden = !isCounter || fields.form.hidden;
    fields.cascadeAck.checked = false;
    syncCascadeGate();
    if (isCounter && !fields.form.hidden) {
      HC.get(`api/entities/${encodeURIComponent(entity.entity_id)}/cascade-scope?state_ts=${point.ts}`)
        .then((data) => {
          const rows = data.scope.short_term + data.scope.hourly;
          fields.cascadeWarning.textContent =
            `Counter: rewrites ${rows.toLocaleString()} statistics rows, all later totals.`;
          fields.cascadeWarning.hidden = false;
        })
        .catch(() => { /* The correction is still allowed; only the preview failed. */ });
    }

    panel.hidden = false;
    showOnGraph(point);
    /* preventScroll: focusing must not undo the scroll that keeps the graph
       in view above the sheet on a narrow screen. */
    if (!fields.form.hidden) fields.newValue.focus({ preventScroll: true });
  }

  fields.cascadeAck.addEventListener('change', syncCascadeGate);
  backfillToggle.addEventListener('click', () => {
    showAverages = !showAverages;
    load();
  });
  fullScale.addEventListener('change', drawPoints);

  fields.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!selected) return;
    // Belt and braces alongside fields.save.disabled: a disabled submit
    // button happens to block a text field's Enter-key implicit submission
    // in the browsers this was checked against, but that is the browser's
    // own choice to make, not a guarantee this code can rely on across every
    // engine Home Assistant's Ingress iframe might run inside — and the
    // cascade scope being seen and acknowledged before a counter correction
    // proceeds is a hard requirement, not only a UX nicety.
    if (isCounter && !fields.form.hidden && !fields.cascadeAck.checked) return;
    const done = HC.busy(fields.save, 'Saving…');
    try {
      await HC.post('api/corrections', {
        entity_id: entity.entity_id,
        state_id: selected.state_id,
        expected_original: selected.value,
        new_value: fields.newValue.value,
        quality: fields.quality.value,
        note: fields.note.value,
      });
      HC.toast('Correction saved.', 'ok');
      document.dispatchEvent(new Event('hr:corrected'));
      panel.hidden = true;
      await load();
      if (walkingSuspects && suspects.length) fixSuspect(suspects[0]);
    } catch (err) {
      HC.toast(err.message, 'error');
    } finally {
      done();
    }
  });

  fields.restore.addEventListener('click', async () => {
    if (!selected || !selected.correction_id) return;
    const done = HC.busy(fields.restore, 'Restoring…');
    try {
      await HC.post(`api/corrections/${selected.correction_id}/restore`);
      HC.toast('Original state value restored.', 'ok');
      document.dispatchEvent(new Event('hr:corrected'));
      panel.hidden = true;
      await load();
    } catch (err) {
      HC.toast(err.message, 'error');
    } finally {
      done();
    }
  });

  document.getElementById('panel-close').addEventListener('click', () => {
    panel.hidden = true;
  });

  /* The buttons show the range and set it through the (hidden) select, which
     holds the state. After a zoom none is pressed. The way back to the listed
     hour is offered whenever the window no longer holds it. */
  function syncRange() {
    rangeButtons.forEach((button) => {
      button.setAttribute('aria-pressed', String(button.dataset.range === rangeSelect.value));
      button.disabled = rangeSelect.disabled;
    });
    zoomChip.hidden = rangeSelect.value !== 'zoom';
    const span = windowSpan();
    toListed.hidden = !at || (at >= windowEnd - span && at <= windowEnd);
    toListed.disabled = rangeSelect.disabled;
  }

  rangeButtons.forEach((button) => button.addEventListener('click', () => {
    rangeSelect.value = button.dataset.range;
    rangeSelect.dispatchEvent(new Event('change'));
  }));

  toListed.addEventListener('click', () => {
    zoomSpan = null;
    const zoomed = rangeSelect.querySelector('option[value="zoom"]');
    if (zoomed) zoomed.remove();
    rangeSelect.value = '86400';
    windowEnd = Math.min(at + 43200, Date.now() / 1000);
    load();
  });

  rangeSelect.addEventListener('change', () => {
    // A new range width starting from something other than "now" would show
    // a window nobody asked for — jump back to the latest data instead.
    zoomSpan = null;
    const zoomed = rangeSelect.querySelector('option[value="zoom"]');
    if (zoomed) zoomed.remove();
    windowEnd = Date.now() / 1000;
    load();
  });

  rangePrev.addEventListener('click', () => {
    windowEnd -= windowSpan();
    load();
  });

  rangeNext.addEventListener('click', () => {
    windowEnd = Math.min(windowEnd + windowSpan(), Date.now() / 1000);
    load();
  });

  let sensitivityTimer = null;
  sensitivitySlider.addEventListener('input', () => {
    sensitivitySlider.setAttribute(
      'aria-valuetext', `Up to ${suspectCount()}`,
    );
    /* Debounced rather than reloading on every drag tick — the slider fires
       continuously while dragged, and each tick is a network round trip. */
    clearTimeout(sensitivityTimer);
    sensitivityTimer = setTimeout(load, 200);
  });

  /* ── Bulk range correction ──────────────────────────────────────────
     Drag across the graph to select a range, then fill it either with a
     single value or a straight-line interpolation between the readings
     just outside the range. Every row still gets its own audit record;
     what changes is that they are chosen and reviewed together. */

  /* Zooming: two fingers on a touch screen, or a trackpad pinch (which arrives
     as a wheel event with Ctrl held). The axis follows the gesture; the
     readings for the new window are fetched once it ends. */
  const touches = new Map();
  let pinch = null;
  let zoomed = null;
  let wheelTimer = null;

  const canZoom = () => !bulkMode && bulkPanel.hidden && chartLoading.hidden && points.length > 0;

  /* How far across the plot area a screen position is, from 0 to 1. */
  const across = (clientX) => {
    const { left, right } = chart.chartArea;
    const x = clientX - canvas.getBoundingClientRect().left;
    return Math.min(1, Math.max(0, (x - left) / (right - left)));
  };

  function preview(anchor, fraction, seconds) {
    const span = Math.min(MAX_SPAN, Math.max(MIN_SPAN, seconds));
    const end = Math.min(Date.now() / 1000, anchor + (1 - fraction) * span);
    zoomed = { span, end };
    chart.options.scales.x.min = (end - span) * 1000;
    chart.options.scales.x.max = end * 1000;
    chart.update('none');
  }

  async function applyZoom() {
    if (!zoomed) return;
    zoomSpan = Math.round(zoomed.span);
    windowEnd = zoomed.end;
    zoomed = null;
    let option = rangeSelect.querySelector('option[value="zoom"]');
    if (!option) {
      option = new Option('Zoomed', 'zoom');
      rangeSelect.add(option);
    }
    rangeSelect.value = 'zoom';
    await load();
    chart.options.scales.x.min = undefined;
    chart.options.scales.x.max = undefined;
    chart.update('none');
  }

  /* What the axis showed when the gesture began, and the moment under it. */
  function grab(clientX) {
    const { min, max } = chart.scales.x;
    const span = (max - min) / 1000;
    return { span, anchor: min / 1000 + across(clientX) * span };
  }

  function fingers() {
    const [a, b] = [...touches.values()];
    return {
      middle: (a.x + b.x) / 2,
      apart: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)),
    };
  }

  canvas.addEventListener('pointerdown', (event) => {
    if (event.pointerType !== 'touch') return;
    touches.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (touches.size !== 2 || !canZoom()) return;
    const { middle, apart } = fingers();
    pinch = { ...grab(middle), apart };
  });

  canvas.addEventListener('pointermove', (event) => {
    if (!touches.has(event.pointerId)) return;
    touches.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (!pinch || touches.size !== 2) return;
    const { middle, apart } = fingers();
    preview(pinch.anchor, across(middle), pinch.span * (pinch.apart / apart));
  });

  const lift = (event) => {
    if (!touches.delete(event.pointerId) || !pinch) return;
    pinch = null;
    applyZoom();
  };
  window.addEventListener('pointerup', lift);
  window.addEventListener('pointercancel', lift);

  canvas.addEventListener('wheel', (event) => {
    // A plain wheel keeps scrolling the page.
    if (!event.ctrlKey) return;
    event.preventDefault();
    if (!canZoom()) return;
    const { span, anchor } = grab(event.clientX);
    preview(anchor, across(event.clientX), span * Math.exp(event.deltaY / 100));
    clearTimeout(wheelTimer);
    wheelTimer = setTimeout(applyZoom, 300);
  }, { passive: false });

  /* A comma is saved as a point, which is what Home Assistant records. Saying
     so as it is typed shows a "1,000" meant as a thousand for what it is. */
  function commaHint(input) {
    const hint = document.getElementById(`${input.id}-hint`);
    const typed = input.value.trim();
    hint.hidden = !/^[+-]?\d*,\d+$/.test(typed);
    hint.textContent = hint.hidden ? '' : `Will be saved as ${typed.replace(',', '.')}`;
  }

  [fields.newValue, bulkFields.value].filter(Boolean).forEach((input) => {
    input.addEventListener('input', () => commaHint(input));
  });

  function setBulkMode(on) {
    bulkMode = on;
    if (on) closeRange();
    document.body.classList.toggle('range-selecting', on);
    // Whatever was already highlighted would stay so, handles and all.
    if (on) window.getSelection().removeAllRanges();
    chartWrap.classList.toggle('bulk-mode', on);
    bulkToggle.textContent = on ? 'Cancel range selection' : 'Correct a range';
    chartHint.textContent = on
      ? 'Drag across the graph to select a range.'
      : 'Click a point on the graph to correct it.';
    if (!on) {
      selectionOverlay.hidden = true;
      dragStartX = null;
    }
  }

  function pixelToTs(clientX) {
    const rect = canvas.getBoundingClientRect();
    const x = clientX - rect.left;
    return chart.scales.x.getValueForPixel(x) / 1000;
  }

  function updateOverlay(x1, x2) {
    const rect = canvas.getBoundingClientRect();
    const left = Math.min(x1, x2) - rect.left;
    const width = Math.abs(x2 - x1);
    selectionOverlay.style.left = `${left}px`;
    selectionOverlay.style.width = `${width}px`;
    selectionOverlay.hidden = false;
  }

  /* A click that barely moves must not be mistaken for a range — it is
     almost certainly someone trying to inspect a point while bulk mode
     happens to still be on. */
  const MIN_DRAG_PIXELS = 6;

  canvas.addEventListener('pointerdown', (event) => {
    if (!bulkMode || !event.isPrimary) return;
    dragStartX = event.clientX;
    updateOverlay(event.clientX, event.clientX);
  });

  window.addEventListener('pointermove', (event) => {
    if (!bulkMode || dragStartX === null) return;
    updateOverlay(dragStartX, event.clientX);
  });

  window.addEventListener('pointerup', (event) => {
    if (!bulkMode || dragStartX === null) return;
    const distance = Math.abs(event.clientX - dragStartX);
    const startClientX = dragStartX;
    dragStartX = null;
    if (distance < MIN_DRAG_PIXELS) {
      selectionOverlay.hidden = true;
      return;
    }
    const tsA = pixelToTs(startClientX);
    const tsB = pixelToTs(event.clientX);
    const inside = (p) => p.ts >= Math.min(tsA, tsB) && p.ts <= Math.max(tsA, tsB);
    const first = points.findIndex(inside);
    if (first < 0) {
      selectionOverlay.hidden = true;
      HC.toast('No readings in that stretch.');
      return;
    }
    let last = first;
    while (points[last + 1] && inside(points[last + 1])) last += 1;
    openRange(first, last);
  });

  /* The browser takes a touch gesture over (a system swipe, say): there is no
     pointerup to follow, so the half-drawn selection has to be dropped here. */
  window.addEventListener('pointercancel', () => {
    dragStartX = null;
    selectionOverlay.hidden = true;
  });

  /* The range is held as the positions of its first and last reading, so each
     end moves one reading at a time: no aiming at the graph needed. */
  let edges = null;
  let previewTimer = null;
  let previewNumber = 0;

  function drawSelection() {
    if (!edges) return;
    const x = (i) => chart.scales.x.getPixelForValue(points[i].ts * 1000);
    const left = x(edges.first) - 4;
    selectionOverlay.style.left = `${left}px`;
    selectionOverlay.style.width = `${x(edges.last) + 4 - left}px`;
    selectionOverlay.hidden = false;
  }

  /* Brings the selection up large, with as much again on either side. */
  function frameSelection() {
    const from = points[edges.first].ts;
    const to = points[edges.last].ts;
    const nearby = Math.max(0, edges.first - 8);
    const after = Math.min(points.length - 1, edges.last + 8);
    const margin = to - from;
    chart.options.scales.x.min = Math.min(points[nearby].ts, from - margin) * 1000;
    chart.options.scales.x.max = Math.max(points[after].ts, to + margin) * 1000;
    drawPoints();
    drawSelection();
  }

  /* Widens the view just enough to keep both edges of the selection on the graph, and
     leaves it alone while they are in view, so that pushing an edge moves only the
     selection and not the axis under it. */
  function keepSelectionInView() {
    const scale = chart.options.scales.x;
    if (scale.min === undefined || scale.max === undefined) return;
    const from = points[edges.first].ts * 1000;
    const to = points[edges.last].ts * 1000;
    const margin = Math.max((to - from) / 4, 1000);
    if (from >= scale.min && to <= scale.max) return;
    if (from < scale.min) scale.min = from - margin;
    if (to > scale.max) scale.max = to + margin;
    drawPoints();
  }

  /* "5 min", "2 h 10 min": how much time the selected readings cover. */
  function spanText(seconds) {
    if (seconds < 1) return '';
    if (seconds < 90) return `${Math.round(seconds)} s`;
    const minutes = Math.round(seconds / 60);
    if (minutes < 90) return `${minutes} min`;
    const hours = Math.floor(minutes / 60);
    if (hours < 48) return `${hours} h${minutes % 60 ? ` ${minutes % 60} min` : ''}`;
    return `${Math.round(minutes / 1440)} days`;
  }

  function showRange(frame = false) {
    const from = points[edges.first];
    const to = points[edges.last];
    bulkRange = { startTs: from.ts, endTs: to.ts + 0.001 }; /* the end is exclusive */
    // The year is on the graph; leaving it out keeps each end on one line.
    const label = (p) => `${HC.formatTime(p.ts).replace(/ \d{4}(,| at)?/, '')} · ${p.value === null ? '—' : p.value}`;
    bulkFields.start.textContent = label(from);
    bulkFields.end.textContent = label(to);
    bulkFields.total.textContent = edges.last - edges.first + 1;
    const covered = spanText(to.ts - from.ts);
    bulkFields.span.textContent = covered ? ` · ${covered}` : '';
    bulkPanel.querySelectorAll('[data-step]').forEach((button) => {
      const at = edges[button.dataset.edge === 'start' ? 'first' : 'last'];
      const limit = Number(button.dataset.step) < 0
        ? (button.dataset.edge === 'start' ? 0 : edges.first)
        : (button.dataset.edge === 'start' ? edges.last : points.length - 1);
      button.disabled = at === limit;
    });
    if (frame) {
      frameSelection();
    } else {
      keepSelectionInView();
      drawSelection();
    }

    /* Saving waits for the server's view of the new range. */
    bulkFields.save.disabled = true;
    bulkFields.why.hidden = true;
    bulkFields.skipRow.hidden = true;
    bulkFields.cascadeWarning.hidden = true;
    previewNumber += 1;
    clearTimeout(previewTimer);
    previewTimer = setTimeout(previewRange, 250);
  }

  async function previewRange() {
    const number = previewNumber;
    const { startTs, endTs } = bulkRange;
    const path = `api/entities/${encodeURIComponent(entity.entity_id)}`;
    if (isCounter) {
      HC.get(`${path}/cascade-scope?state_ts=${startTs}`)
        .then((data) => {
          if (number !== previewNumber) return;
          const rows = data.scope.short_term + data.scope.hourly;
          bulkFields.cascadeWarning.textContent =
            `Counter: rewrites ${rows.toLocaleString()} statistics rows, all later totals.`;
          bulkFields.cascadeWarning.hidden = false;
        })
        .catch(() => { /* The acknowledgement is still asked for. */ });
    }
    try {
      const data = await HC.get(`${path}/bulk-preview?start=${startTs}&end=${endTs}`);
      if (number !== previewNumber) return; /* the range has moved on */
      bulkFields.total.textContent = data.preview.total;
      if (data.preview.already_corrected > 0) {
        bulkFields.skipRow.hidden = false;
        bulkFields.skip.textContent = data.preview.already_corrected;
      }
      bulkCanInterpolate = data.preview.can_interpolate;
      bulkNothingLeft = data.preview.total === data.preview.already_corrected;
      updateBulkSaveState();
    } catch (err) {
      if (number !== previewNumber) return;
      HC.toast(err.message, 'error');
      bulkFields.why.textContent = 'This range could not be checked. Move an end to try again.';
      bulkFields.why.hidden = false;
    }
  }

  function openRange(first, last) {
    if (!correctable) return;
    panel.hidden = true;
    edges = { first, last };
    bulkFields.note.value = '';
    /* One value starts from what was proposed for this stretch. */
    const suspect = suspects.find((s) => s.ts >= points[first].ts && s.ts <= points[last].ts);
    bulkFields.value.value = suspect ? suspect.suggested : '';
    commaHint(bulkFields.value);
    bulkFields.quality.value = suspect ? 'spike' : 'bad_comm';
    setStrategy('interpolate');
    bulkFields.cascadeAckRow.hidden = !isCounter;
    bulkFields.cascadeAck.checked = false;
    bulkNothingLeft = false;
    bulkPanel.hidden = false;
    if (window.matchMedia('(max-width: 900px)').matches) {
      chartWrap.scrollIntoView({ block: 'start' });
    }
    showRange(true);
  }

  function closeRange() {
    if (!edges) return;
    edges = null;
    previewNumber += 1;
    clearTimeout(previewTimer);
    bulkPanel.hidden = true;
    selectionOverlay.hidden = true;
    chart.options.scales.x.min = undefined;
    chart.options.scales.x.max = undefined;
    drawPoints();
  }

  bulkPanel.querySelectorAll('[data-step]').forEach((button) => {
    button.addEventListener('click', () => {
      const step = Number(button.dataset.step);
      if (button.dataset.edge === 'start') {
        edges.first = Math.min(edges.last, Math.max(0, edges.first + step));
      } else {
        edges.last = Math.max(edges.first, Math.min(points.length - 1, edges.last + step));
      }
      showRange();
    });
  });

  extendButton.addEventListener('click', () => openRange(...badRun(points.indexOf(selected))));

  const strategy = () => bulkFields.strategy.querySelector('input:checked').value;
  function setStrategy(value) {
    bulkFields.strategy.querySelector(`input[value="${value}"]`).checked = true;
    bulkFields.valueField.hidden = value === 'interpolate';
    bulkFields.interpolateNotice.hidden = true;
  }

  let bulkCanInterpolate = true;
  let bulkNothingLeft = false;

  /* A greyed button alone looks like a save that did not happen. */
  function whyBlocked(interpolationBlocked, unacknowledged) {
    if (bulkNothingLeft) {
      return 'Nothing to change: there is no reading here that is not already corrected. '
        + 'Restore a correction first to change it again.';
    }
    if (interpolationBlocked) return 'Choose “One value” to save this range.';
    return unacknowledged ? 'Tick the box above to save.' : '';
  }

  /* Two independent reasons can block saving — interpolation being
     impossible for this range, and a counter's cascade needing explicit
     acknowledgement — so the disabled state has to be recomputed from both
     every time, never overwritten by whichever one last had an event fire. */
  function updateBulkSaveState() {
    const wantsInterpolate = strategy() === 'interpolate';
    bulkFields.valueField.hidden = wantsInterpolate;
    bulkFields.interpolateNotice.hidden = !wantsInterpolate || bulkCanInterpolate;

    const interpolationBlocked = wantsInterpolate && !bulkCanInterpolate;
    const cascadeUnacknowledged = isCounter && !bulkFields.cascadeAck.checked;
    const why = whyBlocked(interpolationBlocked, cascadeUnacknowledged);
    bulkFields.why.textContent = why;
    bulkFields.why.hidden = !why;
    bulkFields.save.disabled = Boolean(why);
  }

  bulkFields.strategy.addEventListener('change', updateBulkSaveState);
  bulkFields.cascadeAck.addEventListener('change', updateBulkSaveState);

  bulkFields.form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!bulkRange) return;
    if (isCounter && !bulkFields.cascadeAck.checked) return;

    const done = HC.busy(bulkFields.save, 'Saving…');
    try {
      const payload = {
        start: bulkRange.startTs,
        end: bulkRange.endTs,
        strategy: strategy(),
        quality: bulkFields.quality.value,
        note: bulkFields.note.value,
      };
      if (strategy() === 'constant') {
        payload.value = bulkFields.value.value;
      }
      const data = await HC.post(
        `api/entities/${encodeURIComponent(entity.entity_id)}/bulk-correction`,
        payload
      );
      HC.toast(`Corrected ${data.result.applied} readings.`, 'ok');
      document.dispatchEvent(new Event('hr:corrected'));
      closeRange();
      setBulkMode(false);
      await load();
      if (walkingSuspects && suspects.length) fixSuspect(suspects[0]);
    } catch (err) {
      HC.toast(err.message, 'error');
    } finally {
      done();
    }
  });

  document.getElementById('bulk-panel-close').addEventListener('click', closeRange);

  if (bulkToggle) {
    bulkToggle.addEventListener('click', () => setBulkMode(!bulkMode));
  }

  const moreToggle = document.getElementById('more-toggle');
  moreToggle.addEventListener('click', () => {
    const open = moreToggle.closest('.toolbar').classList.toggle('open');
    moreToggle.setAttribute('aria-expanded', String(open));
  });
  // Where there is room for them, reason and note need no extra tap.
  const roomy = window.matchMedia('(min-width: 901px)').matches;
  document.querySelectorAll('.panel details.more').forEach((d) => { d.open = roomy; });

  /* Inside the overview: tell it how tall this page is, what happened, and
     bring a form that opens below the graph into view. */
  if (window.HR_EMBED) {
    const send = (message) => window.parent.postMessage({ hr: true, ...message }, window.location.origin);
    /* While data loads the page is briefly shorter. Reporting that would shrink
       the frame under the reader and the browser would move the scroll
       position up, so only growth is reported until the loading is over. */
    let reported = 0;
    const report = () => {
      const height = Math.ceil(document.body.getBoundingClientRect().height);
      if (!chartLoading.hidden && height < reported) return;
      reported = height;
      send({ type: 'height', height });
    };
    new ResizeObserver(report).observe(document.body);
    new MutationObserver(report).observe(chartLoading, {
      attributes: true,
      attributeFilter: ['hidden'],
    });
    document.addEventListener('hr:corrected', () => send({ type: 'corrected' }));
    // Escape closes the sensor, unless a form is open: that would lose its input.
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      if (event.target.closest('input, select, textarea')) return;
      if (!panel.hidden || !bulkPanel.hidden) return;
      send({ type: 'close' });
    });
    [panel, bulkPanel].forEach((form) => {
      new MutationObserver(() => {
        if (!form.hidden) {
          form.scrollIntoView({
            block: 'nearest',
            behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches
              ? 'auto' : 'smooth',
          });
        } else {
          // The page is about to get shorter: stay with the graph instead of
          // letting the browser pick a place.
          document.getElementById('chart-wrap').scrollIntoView({ block: 'nearest' });
        }
      }).observe(form, { attributes: true, attributeFilter: ['hidden'] });
    });
  }

  /* A reload or Back opens the page at its saved place before the readings are
     there, when it is only a screen or two tall, so the browser moves it up to
     fit. The place is kept here instead and restored once the page is full.
     Inside the overview the page belongs to the overview, which keeps its own. */
  const scrollKey = `hr-scroll:${window.location.pathname}${window.location.search}`;
  /* Only a reload or Back returns to a saved place; a fresh visit opens at the top. */
  const navigation = performance.getEntriesByType('navigation')[0];
  const returning = navigation && ['reload', 'back_forward'].includes(navigation.type);
  if (!returning) sessionStorage.removeItem(scrollKey);
  if (!window.HR_EMBED) {
    window.history.scrollRestoration = 'manual';
    window.addEventListener('pagehide', () => {
      sessionStorage.setItem(scrollKey, String(window.scrollY));
    });
  }

  buildChart();
  load().then(() => {
    const saved = window.HR_EMBED ? null : sessionStorage.getItem(scrollKey);
    sessionStorage.removeItem(scrollKey);
    if (saved !== null) window.scrollTo(0, Number(saved));
  });
})();
