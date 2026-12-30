/* The sensors most worth looking at, from a scan of every sensor's hourly
   statistics. Each opens its sensor around the hour in question. */

(() => {
  const list = document.getElementById('problem-list');
  const summary = document.getElementById('problems-summary');
  const days = document.getElementById('problem-days');
  const unusualToggle = document.getElementById('unusual-toggle');
  const accepted = document.getElementById('accepted');
  const acceptedList = document.getElementById('accepted-list');
  const SHOW_KEY = 'hr_show_unusual';
  let found = [];

  const showUnusual = () => sessionStorage.getItem(SHOW_KEY) === '1';

  function row(problem) {
    const unit = problem.unit ? ` ${problem.unit}` : '';
    const value = Number(problem.value.toFixed(2));
    const what = problem.is_counter
      ? `jump of <strong>${HC.escape(value)}${HC.escape(unit)}</strong>`
      : `<strong>${HC.escape(value)}${HC.escape(unit)}</strong>`;
    const item = document.createElement('li');
    const href = HC.url(`entity/${encodeURIComponent(problem.entity_id)}`) + `?at=${problem.ts}`;
    item.innerHTML = `<span><a class="entity-link" href="${href}" aria-expanded="false">`
      + `${HC.escape(problem.friendly_name || problem.entity_id)}</a>`
      + `<span class="muted mono">${HC.escape(problem.entity_id)}</span></span>`
      + `<span>${what}<span class="muted">${HC.escape(problem.reason)}</span>`
      + `<span class="muted">${HC.escape(HC.formatTime(problem.ts))}</span></span>`
      + `<span class="row"><button type="button" data-accept="${HC.escape(problem.entity_id)}" `
      + `data-ts="${problem.ts}" title="Treat this level as ordinary for this sensor">`
      + 'Not a problem</button></span>';
    return item;
  }

  /* Faults that cannot be true come first and always show. Merely unusual
     values are guesses, so they wait behind a button. */
  function render() {
    const certain = found.filter((p) => p.certain);
    const unusual = found.filter((p) => !p.certain);
    const shown = showUnusual() ? found : certain;
    list.replaceChildren(...shown.map(row));
    unusualToggle.hidden = unusual.length === 0;
    unusualToggle.textContent = showUnusual()
      ? 'Hide the merely unusual'
      : `Also unusual (${unusual.length})`;
    if (!found.length) {
      summary.textContent = 'Nothing far out of the ordinary.';
    } else if (!certain.length && !showUnusual()) {
      summary.textContent = 'Nothing certainly wrong.';
    } else {
      summary.textContent = showUnusual() ? 'Certain first, then unusual.' : 'Cannot be true.';
    }
  }

  async function loadAccepted() {
    const data = await HC.get('api/accepted-levels');
    accepted.hidden = data.levels.length === 0;
    acceptedList.innerHTML = data.levels.map((level) => (
      `<li><span class="mono">${HC.escape(level.entity_id)}</span>: `
      + `${HC.escape(Number(level.low.toFixed(2)))} to ${HC.escape(Number(level.high.toFixed(2)))} `
      + `is ordinary <button type="button" data-reset="${HC.escape(level.entity_id)}">`
      + 'Reset</button></li>'
    )).join('');
  }

  // `keep` leaves the list on screen while the scan runs; see entities.js.
  let loadNumber = 0;
  async function load(keep = false) {
    const number = ++loadNumber;
    summary.textContent = 'Scanning…';
    if (!keep) list.replaceChildren();
    try {
      const data = await HC.whileScanning(
        () => HC.get(`api/problems?days=${days.value}`),
        () => number === loadNumber,
      );
      if (number !== loadNumber) return;
      found = data.problems;
      render();
      document.dispatchEvent(new Event('hr:problems-rendered'));
      loadAccepted().catch(() => {});
    } catch (err) {
      if (number === loadNumber) summary.textContent = err.message;
    }
  }

  list.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-accept]');
    if (!button) return;
    const done = HC.busy(button, 'Saving…');
    try {
      await HC.post('api/accepted-levels', {
        entity_id: button.dataset.accept,
        ts: Number(button.dataset.ts),
        days: Number(days.value),
      });
      HC.toast('Accepted. Reset it under "Accepted levels" below.', 'ok');
      await load(true);
    } catch (err) {
      HC.toast(err.message, 'error');
      done();
    }
  });

  acceptedList.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-reset]');
    if (!button) return;
    try {
      await HC.delete(`api/accepted-levels/${encodeURIComponent(button.dataset.reset)}`);
      await load();
    } catch (err) {
      HC.toast(err.message, 'error');
    }
  });

  unusualToggle.addEventListener('click', () => {
    sessionStorage.setItem(SHOW_KEY, showUnusual() ? '0' : '1');
    render();
  });

  days.addEventListener('change', () => load());
  // The back button can bring this page back as it was left.
  window.addEventListener('pageshow', (event) => { if (event.persisted) load(); });
  document.addEventListener('hr:reload-problems', () => load(true));
  load();
})();
