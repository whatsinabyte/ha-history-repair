/* Opens a sensor inside the overview, under the row that was clicked, so there
   is nothing to navigate away from: Close folds it and the list is where it
   was. The sensor page itself is shown in a frame, as `?embed=1`, and tells
   this page how tall it is and what happened in it. */

(() => {
  const list = document.getElementById('problem-list');
  const rows = document.getElementById('entity-rows');
  let open = null;
  let stale = false;
  let wanted = openFromAddress();

  function openFromAddress() {
    const params = new URLSearchParams(window.location.hash.slice(1));
    const entity = params.get('open');
    return entity ? { entity, at: params.get('at') } : null;
  }

  // Smooth scrolling unless the reader has asked for less movement.
  const motion = () => (window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth');

  const address = (entity, at) => `#open=${encodeURIComponent(entity)}${at ? `&at=${at}` : ''}`;

  function parse(link) {
    const url = new URL(link.href, window.location.href);
    const entity = decodeURIComponent(url.pathname.split('/entity/')[1] || '');
    return { entity, at: url.searchParams.get('at') };
  }

  /* Opening a sensor adds one step to the history, so Back closes it, as a
     reader on a phone expects. A sensor opened from an address has no step of
     its own: Back there leaves the page, so closing does not use it. */
  function close() {
    if (!open) return;
    if (window.history.state && window.history.state.hrPushed) {
      window.history.back(); // popstate folds it
      return;
    }
    fold(true);
    window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
  }

  function fold(reload) {
    if (!open) return;
    const { anchor, detail, link } = open;
    clearTimeout(open.slow);
    detail.remove();
    anchor.classList.remove('is-open');
    open = null;
    document.body.classList.remove('has-detail');
    link.removeAttribute('aria-expanded');
    if (!reload) return;
    anchor.scrollIntoView({ block: 'nearest' });
    link.focus({ preventScroll: true });
    if (stale) {
      stale = false;
      document.dispatchEvent(new Event('hr:reload-problems'));
      document.dispatchEvent(new Event('hr:reload-entities'));
    }
  }

  function show(anchor, link, entity, at, how) {
    const switching = Boolean(open);
    fold(false);
    const src = HC.url(`entity/${encodeURIComponent(entity)}`)
      + `?embed=1${at ? `&at=${at}` : ''}`;
    const first = link.firstChild;
    const name = (first && first.nodeType === Node.TEXT_NODE ? first.textContent : link.textContent).trim();
    const inner = `<div class="detail-bar"><span class="detail-title">${HC.escape(name)}</span>`
      + '<button type="button" data-close>&#10005; Close</button>'
      + '</div><p class="detail-loading muted" role="status">Loading…</p>'
      + `<iframe title="${HC.escape(entity)}" src="${HC.escape(src)}"></iframe>`;
    let detail;
    if (anchor.tagName === 'TR') {
      detail = document.createElement('tr');
      detail.innerHTML = `<td colspan="5">${inner}</td>`;
    } else {
      detail = document.createElement('li');
      detail.innerHTML = inner;
    }
    detail.classList.add('detail');
    anchor.after(detail);
    anchor.classList.add('is-open');
    const note = detail.querySelector('.detail-loading');
    const slow = setTimeout(() => {
      note.textContent = 'Still loading. If nothing appears, close this and try again.';
    }, 15000);
    open = { anchor, detail, link, slow, note, entity, at, frame: detail.querySelector('iframe') };
    document.body.classList.add('has-detail');
    link.setAttribute('aria-expanded', 'true');
    if (how === 'push' && !switching) {
      window.history.pushState({ hrPushed: true }, '', address(entity, at));
    } else {
      window.history.replaceState(window.history.state, '', address(entity, at));
    }
    anchor.scrollIntoView({ block: 'start', behavior: motion() });
  }

  document.addEventListener('click', (event) => {
    const closer = event.target.closest('[data-close]');
    if (closer) {
      close();
      return;
    }
    const link = event.target.closest('#problem-list a.entity-link, #entity-rows a');
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    const anchor = link.closest('li, tr');
    if (open && open.anchor === anchor) {
      close();
      return;
    }
    const { entity, at } = parse(link);
    show(anchor, link, entity, at, 'push');
  });

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !open || event.defaultPrevented) return;
    if (event.target.closest('input, select, textarea')) return;
    close();
  });

  window.addEventListener('message', (event) => {
    if (event.origin !== window.location.origin || !event.data || !event.data.hr) return;
    if (!open || event.source !== open.frame.contentWindow) return;
    const message = event.data;
    if (message.type === 'height') {
      open.note.hidden = true;
      open.frame.style.height = `${message.height}px`;
    } else if (message.type === 'toast') {
      HC.toast(message.message, message.kind, message.duration);
    } else if (message.type === 'close') {
      close();
    } else if (message.type === 'corrected') {
      stale = true;
    }
  });

  /* A link or a reload with the address of an open sensor opens it again, once
     the row it belongs to has been drawn. */
  function reopen() {
    if (!wanted || open) return;
    const encoded = encodeURIComponent(wanted.entity);
    const link = [...document.querySelectorAll('#problem-list a.entity-link, #entity-rows a')]
      .find((a) => {
        const found = parse(a);
        return found.entity === wanted.entity && (found.at || null) === (wanted.at || null);
      }) || document.querySelector(`#entity-rows a[href$="entity/${encoded}"]`);
    if (!link) return;
    const { entity, at } = wanted;
    wanted = null;
    show(link.closest('li, tr'), link, entity, at, 'restore');
  }

  // Back and Forward: the address says which sensor should be open.
  window.addEventListener('popstate', () => {
    const asked = openFromAddress();
    if (!asked) {
      fold(true);
      return;
    }
    if (open && open.entity === asked.entity && (open.at || null) === (asked.at || null)) return;
    fold(false);
    wanted = asked;
    reopen();
  });

  document.addEventListener('hr:problems-rendered', reopen);
  document.addEventListener('hr:entities-rendered', reopen);
  if (list && rows) window.addEventListener('pagehide', () => { stale = false; });
})();
