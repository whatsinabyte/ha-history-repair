/* Corrections audit manager: the full trail, with restore. */

(() => {
  const rows = document.getElementById('rows');
  const hideRestored = document.getElementById('hide-restored');
  const orphanedBanner = document.getElementById('orphaned-banner');
  const exportCsv = document.getElementById('export-csv');
  const bar = document.getElementById('restore-bar');
  const selectAll = document.getElementById('select-all');
  const restoreSelected = document.getElementById('restore-selected');
  const listLimit = document.getElementById('list-limit');
  const filter = document.getElementById('filter');
  const selectAllLabel = document.getElementById('select-all-label');
  let loaded = [];
  /* Corrections made within this many seconds of each other, on one sensor
     with one reason and note, were saved together. */
  const SAME_SAVE_SECONDS = 5;

  // Same reasoning as the entities page's filter/search: remembered per tab,
  // so navigating away via the topbar (Entities) and back (Corrections)
  // does not silently reset it to the default every time.
  try {
    hideRestored.checked = sessionStorage.getItem('hr_hide_restored') === '1';
  } catch (err) {
    /* Defaults to unchecked, same as before this existed. */
  }

  function updateExportLink() {
    const query = hideRestored.checked ? '?include_restored=0' : '';
    exportCsv.href = HC.url(`api/corrections/export.csv${query}`);
  }

  const QUALITY_LABELS = {
    bad_comm: 'Bad communication',
    out_of_range: 'Out of range',
    spike: 'Spike',
    frozen: 'Frozen',
    uncertain: 'Uncertain',
  };

  const savedAt = (c) => {
    const iso = String(c.created_at);
    return Date.parse(/[Zz]|[+-]\d\d:\d\d$/.test(iso) ? iso : `${iso}Z`) / 1000;
  };

  function together(corrections) {
    const groups = [];
    corrections.forEach((c) => {
      const group = groups[groups.length - 1];
      const last = group && group[group.length - 1];
      if (last && ['entity_id', 'created_by', 'quality', 'note'].every((k) => last[k] === c[k])
          && Math.abs(savedAt(last) - savedAt(c)) <= SAME_SAVE_SECONDS) {
        group.push(c);
      } else {
        groups.push([c]);
      }
    });
    return groups;
  }

  function row(c, group) {
    const restored = Boolean(c.restored_at);
    const href = HC.url(`entity/${encodeURIComponent(c.entity_id)}`);
    const action = restored
      ? `<span class="muted">Restored ${HC.escape(HC.formatIsoTime(c.restored_at))}</span>`
      : `<label class="tick"><input type="checkbox" data-id="${c.id}"><span>Restore</span></label>`;
    const note = c.note ? `<div class="muted">${HC.escape(c.note)}</div>` : '';
    const member = group === null ? '' : ` data-group="${group}" hidden`;
    return `<tr${restored ? ' class="muted"' : ''}${member}>
      <td data-label="Entity"><a href="${href}" class="mono">${HC.escape(c.entity_id)}</a></td>
      <td data-label="Recorded at">${HC.escape(HC.formatTime(c.state_ts))}</td>
      <td class="mono" data-label="Original">${HC.escape(c.original_value)}</td>
      <td class="mono" data-label="Corrected to">${HC.escape(c.corrected_value)}</td>
      <td data-label="Reason">${HC.escape(QUALITY_LABELS[c.quality] || c.quality)}${note}</td>
      <td data-label="By">${HC.escape(c.created_by)}</td>
      <td>${action}</td>
    </tr>`;
  }

  function header(group, index) {
    const open = group.filter((c) => !c.restored_at).length;
    const times = group.map((c) => c.state_ts);
    const tick = open
      ? `<input type="checkbox" data-select-group="${index}">`
      : '';
    return `<tr class="group"><td colspan="7"><div class="group-line">
      <label class="tick">${tick}<span><strong class="mono">${HC.escape(group[0].entity_id)}</strong><br>
        <span class="muted">${group.length} readings${open ? '' : ', restored'} ·
        ${HC.escape(HC.formatTime(Math.min(...times)))} –
        ${HC.escape(HC.formatTime(Math.max(...times)))}</span></span></label>
      <button type="button" data-show="${index}" aria-expanded="false">Show</button>
    </div></td></tr>`;
  }

  /* Every word typed has to occur somewhere in what the row shows. */
  function matching(words) {
    return loaded.filter((c) => {
      const text = [c.entity_id, QUALITY_LABELS[c.quality] || c.quality, c.note,
        c.original_value, c.corrected_value, c.created_by, HC.formatTime(c.state_ts)]
        .join(' ').toLowerCase();
      return words.every((word) => text.includes(word));
    });
  }

  function render() {
    const words = filter.value.toLowerCase().split(/\s+/).filter(Boolean);
    const corrections = words.length ? matching(words) : loaded;
    /* A tick stays while its row is shown; a filtered-out one is dropped, so
       that nothing unseen gets restored. */
    const kept = new Set(ticks().filter((b) => b.checked).map((b) => b.dataset.id));
    listLimit.hidden = loaded.length < 500;
    bar.hidden = !corrections.some((c) => !c.restored_at);
    selectAllLabel.textContent = words.length ? 'Select all filtered' : 'Select all';
    if (!corrections.length) {
      const nothing = loaded.length ? 'Nothing matches the filter.' : 'No corrections yet.';
      rows.innerHTML = `<tr><td colspan="7" class="muted">${nothing}</td></tr>`;
    } else {
      rows.innerHTML = together(corrections).map((group, index) => (group.length === 1
        ? row(group[0], null)
        : header(group, index) + group.map((c) => row(c, index)).join(''))).join('');
    }
    ticks().forEach((box) => { box.checked = kept.has(box.dataset.id); });
    syncSelection();
  }

  const ticks = (group) => [...rows.querySelectorAll(
    group === undefined ? '[data-id]' : `[data-group="${group}"] [data-id]`,
  )];

  /* The boxes that stand for several others, and the button's count. */
  function mirror(box, boxes) {
    const on = boxes.filter((b) => b.checked).length;
    box.checked = on > 0 && on === boxes.length;
    box.indeterminate = on > 0 && on < boxes.length;
  }

  function syncSelection() {
    const all = ticks();
    rows.querySelectorAll('[data-select-group]').forEach((box) => {
      mirror(box, ticks(box.dataset.selectGroup));
    });
    mirror(selectAll, all);
    const chosen = all.filter((b) => b.checked).length;
    restoreSelected.disabled = chosen === 0;
    restoreSelected.textContent = chosen ? `Restore selected (${chosen})` : 'Restore selected';
  }

  function renderOrphaned(corrections) {
    if (!corrections.length) {
      orphanedBanner.innerHTML = '';
      return;
    }
    const items = corrections.map((c) => {
      const href = HC.url(`entity/${encodeURIComponent(c.entity_id)}`);
      return `<li>
        <a href="${href}" class="mono">${HC.escape(c.entity_id)}</a> —
        this app wrote <span class="mono">${HC.escape(c.corrected_value)}</span>,
        but the recorder now holds something else, likely from a restored backup.
        <button type="button" class="danger" data-dismiss="${c.id}">Dismiss</button>
        or open the entity above to re-apply the correction yourself.
      </li>`;
    }).join('');
    orphanedBanner.innerHTML = `<div class="notice warn">
      <strong>${corrections.length} correction(s) no longer match the database.</strong>
      A Home Assistant backup was likely restored after these were made. Nothing
      is changed automatically — dismiss each one to accept the current state value,
      or re-apply the correction from the entity page.
      <ul style="margin: 8px 0 0; padding-left: 20px;">${items}</ul>
    </div>`;
  }

  async function loadOrphaned() {
    try {
      const data = await HC.get('api/corrections/orphaned');
      renderOrphaned(data.corrections);
    } catch {
      // Non-critical: the main corrections table below still loads and is
      // more informative than a banner failure would be.
    }
  }

  async function load() {
    rows.innerHTML = '<tr><td colspan="7" class="muted">Loading…</td></tr>';
    const query = hideRestored.checked ? '?include_restored=0' : '';
    updateExportLink();
    try {
      const data = await HC.get(`api/corrections${query}`);
      loaded = data.corrections;
      render();
    } catch (err) {
      rows.innerHTML = `<tr><td colspan="7"><div class="notice error">${HC.escape(err.message)}</div></td></tr>`;
    }
    loadOrphaned();
  }

  rows.addEventListener('change', (event) => {
    const { selectGroup } = event.target.dataset;
    if (selectGroup !== undefined) {
      ticks(selectGroup).forEach((box) => { box.checked = event.target.checked; });
    }
    syncSelection();
  });

  filter.addEventListener('input', render);

  selectAll.addEventListener('change', () => {
    ticks().forEach((box) => { box.checked = selectAll.checked; });
    syncSelection();
  });

  rows.addEventListener('click', (event) => {
    const button = event.target.closest('[data-show]');
    if (!button) return;
    const open = button.getAttribute('aria-expanded') !== 'true';
    button.setAttribute('aria-expanded', String(open));
    button.textContent = open ? 'Hide' : 'Show';
    rows.querySelectorAll(`[data-group="${button.dataset.show}"]`)
      .forEach((tr) => { tr.hidden = !open; });
  });

  restoreSelected.addEventListener('click', async () => {
    const ids = ticks().filter((b) => b.checked).map((b) => Number(b.dataset.id));
    const done = HC.busy(restoreSelected, 'Restoring…');
    try {
      const { result } = await HC.post('api/corrections/restore', { ids });
      const count = `Restored ${result.restored} reading${result.restored === 1 ? '' : 's'}.`;
      if (result.skipped.length) {
        HC.toast(`${count} ${result.skipped.length} left as they were: ${result.skipped[0]}`,
          'error', 12000);
      } else {
        HC.toast(count, 'ok');
      }
      done();
      await load();
    } catch (err) {
      HC.toast(err.message, 'error');
      done();
    }
  });

  orphanedBanner.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-dismiss]');
    if (!button) return;
    button.disabled = true;
    try {
      await HC.post(`api/corrections/${button.dataset.dismiss}/dismiss`);
      HC.toast('Dismissed.', 'ok');
      await loadOrphaned();
    } catch (err) {
      HC.toast(err.message, 'error');
      button.disabled = false;
    }
  });

  /* Changes to a running total have no reading behind them, so they are
     listed apart from the corrections. */
  const adjustments = document.getElementById('adjustments');
  const adjustmentList = document.getElementById('adjustment-list');

  async function loadAdjustments() {
    const data = await HC.get('api/adjustments');
    adjustments.hidden = data.adjustments.length === 0;
    const number = (v) => v.toLocaleString(undefined, { maximumFractionDigits: 2 });
    adjustmentList.innerHTML = data.adjustments.map((a) => {
      const unit = a.unit ? ` ${HC.escape(a.unit)}` : '';
      const action = a.undone_at
        ? '<span class="muted">Undone</span>'
        : `<button type="button" data-undo="${a.id}">Undo</button>`;
      return `<li><span class="mono">${HC.escape(a.entity_id)}</span>, hour from `
        + `${HC.escape(HC.formatTime(a.hour_ts))}: ${number(a.old_change)}${unit} → `
        + `${number(a.new_change)}${unit} <span class="muted">by ${HC.escape(a.created_by)}</span> `
        + `${action}</li>`;
    }).join('');
  }

  adjustmentList.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-undo]');
    if (!button) return;
    const done = HC.busy(button, 'Undoing…');
    try {
      await HC.post(`api/adjustments/${button.dataset.undo}/undo`);
      HC.toast('Undone.', 'ok');
      await loadAdjustments();
    } catch (err) {
      HC.toast(err.message, 'error');
      done();
    }
  });

  loadAdjustments().catch((err) => HC.toast(err.message, 'error'));

  hideRestored.addEventListener('change', () => {
    try {
      sessionStorage.setItem('hr_hide_restored', hideRestored.checked ? '1' : '0');
    } catch (err) {
      /* Best-effort only — this tab's own toggle still works either way. */
    }
    load();
  });

  load();
})();
