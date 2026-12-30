/* The sensor picker beside the graph: moving from one sensor to the next
   without leaving the workspace. On a narrow screen it is a drawer. */

(() => {
  const LIMIT = 50;
  const FILTERS_KEY = 'hr_entities_filters';
  const sidebar = document.getElementById('sidebar');
  const toggle = document.getElementById('picker-toggle');
  const search = document.getElementById('side-search');
  const list = document.getElementById('side-list');
  const more = document.getElementById('side-more');
  const problems = document.getElementById('side-problems');
  const problemList = document.getElementById('side-problem-list');
  const current = window.HR_ENTITY.entity_id;
  let timer = null;
  let request = 0;

  /* The search term is shared with the entity table, so it survives moving
     between the two. */
  function filters() {
    try {
      return new URLSearchParams(sessionStorage.getItem(FILTERS_KEY) || '');
    } catch (err) {
      return new URLSearchParams();
    }
  }

  function remember(term) {
    const params = filters();
    params.delete('offset');
    if (term) params.set('search', term); else params.delete('search');
    try {
      sessionStorage.setItem(FILTERS_KEY, params.toString());
    } catch (err) {
      /* Best-effort only. */
    }
  }

  function row(entityId, name, query = '') {
    const item = document.createElement('li');
    const link = document.createElement('a');
    link.href = HC.url(`entity/${encodeURIComponent(entityId)}`) + query;
    link.textContent = name || entityId;
    link.title = entityId;
    if (entityId === current) link.setAttribute('aria-current', 'page');
    item.append(link);
    return item;
  }

  async function loadList() {
    const params = new URLSearchParams({ limit: LIMIT });
    const term = search.value.trim();
    if (term) params.set('search', term);
    request += 1;
    const mine = request;
    try {
      const data = await HC.get(`api/entities?${params}`);
      // A slower answer to an earlier keystroke must not replace a newer one.
      if (mine !== request) return;
      list.replaceChildren(...data.entities.map((e) => row(e.entity_id, e.friendly_name)));
      more.hidden = data.total <= LIMIT;
      more.textContent = `${data.total - LIMIT} more: type to narrow the list.`;
    } catch (err) {
      HC.toast(err.message, 'error');
    }
  }

  /* The same choice as on the overview: faults that cannot be true, and the
     merely unusual only on request. */
  const unusualButton = document.getElementById('side-unusual');
  const showUnusual = () => sessionStorage.getItem('hr_show_unusual') === '1';
  let found = [];

  function renderProblems() {
    const unusual = found.filter((p) => !p.certain);
    const shown = showUnusual() ? found : found.filter((p) => p.certain);
    problems.hidden = found.length === 0;
    problemList.replaceChildren(
      ...shown.map((p) => row(p.entity_id, p.friendly_name, `?at=${p.ts}`)),
    );
    unusualButton.hidden = unusual.length === 0;
    unusualButton.textContent = showUnusual() ? 'Hide the unusual' : `Also unusual (${unusual.length})`;
  }

  unusualButton.addEventListener('click', () => {
    sessionStorage.setItem('hr_show_unusual', showUnusual() ? '0' : '1');
    renderProblems();
  });

  async function loadProblems() {
    try {
      found = (await HC.whileScanning(() => HC.get('api/problems'))).problems;
      renderProblems();
    } catch (err) {
      /* The list below still works without the scan. */
    }
  }

  search.value = filters().get('search') || '';
  search.addEventListener('input', () => {
    remember(search.value.trim());
    clearTimeout(timer);
    timer = setTimeout(loadList, 250);
  });

  toggle.addEventListener('click', () => {
    const open = sidebar.classList.toggle('open');
    toggle.setAttribute('aria-expanded', String(open));
  });

  // A correction can take a sensor off the list, or move it.
  document.addEventListener('hr:corrected', loadProblems);
  // The back button can bring this page back as it was left.
  window.addEventListener('pageshow', (event) => { if (event.persisted) loadProblems(); });

  loadList();
  loadProblems();
})();
