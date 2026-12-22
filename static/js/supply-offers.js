// The offers list, worked through without leaving it. Every control here is a real link or
// form, so the list works without this script; with it, only the part that changed is
// fetched, and the address keeps the filters for a reload, a bookmark or the way back.
document.addEventListener('DOMContentLoaded', () => {
  const root = document.querySelector('[data-offers-page]');
  if (!root) return;
  const form = root.querySelector('[data-offer-filters]');
  const text = JSON.parse(document.getElementById('supplier-i18n')?.textContent || '{}');

  const FRAGMENT = 'X-Panel-Fragment';
  const SEARCH_DELAY_MS = 300;
  const headers = { [FRAGMENT]: '1' };

  const parse = (html) => new DOMParser().parseFromString(html, 'text/html');

  const announceSwap = (node) => {
    document.dispatchEvent(new CustomEvent('supply:swap', { detail: { root: node } }));
  };

  // A login page or an error page is not a fragment, and only the browser can show it.
  const fetchFragment = async (url, options = {}) => {
    const response = await fetch(url, {
      credentials: 'same-origin',
      ...options,
      headers: { ...headers, ...(options.headers || {}) },
    });
    if (response.headers.get(FRAGMENT) !== '1') {
      throw Object.assign(new Error('not a fragment'), {
        movedOn: response.ok && response.redirected,
      });
    }
    return parse(await response.text());
  };

  // The parts outside the swapped one that count or link by it: the sections' numbers, the
  // row's button, the plan being supplied. A list of options keeps its box, so its focus stays.
  const applySwaps = (page) => {
    for (const template of page.querySelectorAll('template[data-swap]')) {
      const target = document.getElementById(template.dataset.swap);
      const fresh = template.content.firstElementChild;
      if (!target || !fresh) continue;
      if (target.tagName === 'SELECT') {
        const chosen = target.value;
        target.replaceChildren(...fresh.children);
        target.value = chosen;
      } else {
        target.replaceWith(fresh);
        markOpeners(fresh.parentElement);
      }
    }
  };

  const busy = (node, on) => {
    if (!node) return;
    if (on) node.setAttribute('aria-busy', 'true');
    else node.removeAttribute('aria-busy');
  };

  /* The filters */

  let listRequest = null;
  let searchTimer = null;
  const pageAddress = () => window.location.pathname + window.location.search;
  let shownAddress = pageAddress();
  let sortChosen = new URLSearchParams(window.location.search).has('sort');

  const formUrl = () => {
    const params = new URLSearchParams();
    for (const [name, value] of new FormData(form)) {
      // An empty search still counts while a plan is being supplied: the plan brings its own.
      if (value === '' && !(name === 'q' && form.elements.plan)) continue;
      if (value === 'all' && name !== 'supplier') continue;
      // The server picks the order until the operator does.
      if (name === 'sort' && !sortChosen) continue;
      params.append(name, value);
    }
    const query = params.toString();
    return query ? `${form.action}?${query}` : form.action;
  };

  const syncForm = (url) => {
    const params = new URL(url, window.location.href).searchParams;
    sortChosen = params.has('sort');
    for (const field of form.elements) {
      if (!field.name || field.type === 'hidden') continue;
      if (field.type === 'checkbox') {
        field.checked = params.getAll(field.name).includes(field.value);
      } else if (field.tagName === 'SELECT') {
        const wanted = params.get(field.name) || 'all';
        if ([...field.options].some((option) => option.value === wanted)) field.value = wanted;
      } else {
        field.value = params.get(field.name) || '';
      }
    }
    document.dispatchEvent(new CustomEvent('supply:filters'));
  };

  const loadResults = async (url, { push = false } = {}) => {
    window.clearTimeout(searchTimer);
    if (listRequest) listRequest.abort();
    const request = new AbortController();
    listRequest = request;
    const current = root.querySelector('[data-offer-results]');
    busy(current, true);
    try {
      const page = await fetchFragment(url, { signal: request.signal });
      const next = page.querySelector('[data-offer-results]');
      if (!next) throw new Error('no results');
      const label = form.querySelector('[data-extra-count-label]');
      const extras = Number(next.dataset.extraCount || 0);
      if (label) {
        label.hidden = extras === 0;
        label.textContent = text.english
          ? String(extras)
          : String(extras).replace(/\d/g, (digit) => '۰۱۲۳۴۵۶۷۸۹'[Number(digit)]);
      }
      if (form.elements.sort) form.elements.sort.value = next.dataset.sort;
      current.replaceWith(next);
      applySwaps(page);
      window.history[push ? 'pushState' : 'replaceState'](null, '', url);
      shownAddress = pageAddress();
      // The rate and the refresh lead back here too, to the list as it is filtered now.
      for (const field of root.querySelectorAll('input[data-list-url]')) {
        field.value = next.dataset.listUrl;
      }
      announceSwap(next);
      return next;
    } catch (error) {
      if (error.name !== 'AbortError') window.location.assign(url);
      return null;
    } finally {
      if (listRequest === request) {
        listRequest = null;
        busy(root.querySelector('[data-offer-results]'), false);
      }
    }
  };

  if (form) {
    const submitButton = form.querySelector('[data-offer-submit]');
    if (submitButton) submitButton.hidden = true;
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      loadResults(formUrl());
    });
    form.addEventListener('input', (event) => {
      if (event.target.type !== 'search' || event.target.name !== 'q') return;
      window.clearTimeout(searchTimer);
      searchTimer = window.setTimeout(() => loadResults(formUrl()), SEARCH_DELAY_MS);
    });
    form.addEventListener('change', (event) => {
      // The search has its own delay above, and the box that finds a supplier filters nothing.
      if (event.target.name === 'q' || event.target.matches('[data-picker-search]')) return;
      if (event.target.name === 'sort') sortChosen = true;
      loadResults(formUrl());
    });
  }

  // The addresses of earlier pages are full pages, so the browser loads them itself. A link
  // to a place on this page fires the same event and has nothing to load.
  window.addEventListener('popstate', () => {
    if (pageAddress() !== shownAddress) window.location.reload();
  });

  /* One offer's panel */

  const openers = (offer) => offer.querySelectorAll('[data-offer-open]');

  const showPanel = (offer, open) => {
    const slot = offer.querySelector('[data-offer-panel-slot]');
    slot.hidden = !open;
    offer.toggleAttribute('data-open', open);
    for (const opener of openers(offer)) opener.setAttribute('aria-expanded', String(open));
  };

  // The end of a long panel is far below its row, so closing it brings the row back in view.
  const closePanel = (offer) => {
    showPanel(offer, false);
    const opener = openers(offer)[0];
    opener?.focus({ preventScroll: true });
    if (offer.getBoundingClientRect().top < 0) offer.scrollIntoView({ block: 'start' });
  };

  const markOpeners = (node) => {
    for (const opener of node.querySelectorAll('[data-offer-open]')) {
      const offer = opener.closest('[data-offer]');
      opener.setAttribute('role', 'button');
      opener.setAttribute('aria-expanded', String(Boolean(offer?.hasAttribute('data-open'))));
    }
  };

  // Puts a fetched panel in its row and refreshes the parts of the page it speaks for.
  const placePanel = (offer, page, { focus = '' } = {}) => {
    const slot = offer.querySelector('[data-offer-panel-slot]');
    const panel = page.querySelector('[data-offer-panel]');
    if (!panel) throw Object.assign(new Error('no panel'), { movedOn: true });
    slot.replaceChildren(panel);
    applySwaps(page);
    showPanel(offer, true);
    announceSwap(slot);
    if (focus) slot.querySelector(focus)?.focus({ preventScroll: true });
  };

  const failure = (offer) => {
    const slot = offer.querySelector('[data-offer-panel-slot]');
    slot.querySelector('[data-offer-failure]')?.remove();
    const note = document.createElement('p');
    note.className = 'offer-panel__error';
    note.dataset.offerFailure = '';
    note.setAttribute('role', 'alert');
    note.textContent = text.linkFailed || '';
    slot.prepend(note);
    showPanel(offer, true);
  };

  const loadPanel = async (offer, url, options) => {
    if (offer.getAttribute('aria-busy') === 'true') return;
    busy(offer, true);
    try {
      placePanel(offer, await fetchFragment(url), options);
    } catch {
      window.location.assign(url);
    } finally {
      busy(offer, false);
    }
  };

  const plainClick = (event) =>
    event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;

  root.addEventListener('click', (event) => {
    if (!plainClick(event)) return;
    const nav = event.target.closest('a[data-offer-nav]');
    if (nav) {
      event.preventDefault();
      syncForm(nav.href);
      loadResults(nav.href, { push: Boolean(nav.rel) }).then((results) => {
        if (!results) return;
        if (nav.rel) results.scrollIntoView({ block: 'start' });
        results.focus({ preventScroll: true });
      });
      return;
    }
    const swap = event.target.closest('a[data-offer-swap]');
    if (swap) {
      event.preventDefault();
      loadPanel(swap.closest('[data-offer]'), swap.href, { focus: '[data-plan-search] [type="search"]' });
      return;
    }
    if (event.target.closest('[data-offer-close]')) {
      closePanel(event.target.closest('[data-offer]'));
      return;
    }
    const opener = event.target.closest('a[data-offer-open]');
    if (!opener) return;
    const offer = opener.closest('[data-offer]');
    event.preventDefault();
    if (offer.hasAttribute('data-open')) {
      showPanel(offer, false);
    } else if (offer.querySelector('[data-offer-panel]')) {
      showPanel(offer, true);
    } else {
      loadPanel(offer, opener.href);
    }
  });

  root.addEventListener('keydown', (event) => {
    const opener = event.target.closest?.('a[data-offer-open]');
    if (opener && event.key === ' ') {
      event.preventDefault();
      opener.click();
    }
    if (event.key === 'Escape') {
      const slot = event.target.closest?.('[data-offer-panel-slot]');
      // In a search box the key clears what was typed first.
      if (!slot || (event.target.type === 'search' && event.target.value)) return;
      closePanel(slot.closest('[data-offer]'));
    }
  });

  /* Finding a plan inside the panel, and the actions on a link */

  let planRequest = null;
  let planTimer = null;

  const searchPlans = async (search) => {
    window.clearTimeout(planTimer);
    if (planRequest) planRequest.abort();
    const request = new AbortController();
    planRequest = request;
    const results = search.closest('.plan-picker').querySelector('[data-plan-results]');
    busy(results, true);
    const url = `${search.action}?${new URLSearchParams(new FormData(search))}`;
    try {
      const next = (await fetchFragment(url, { signal: request.signal })).querySelector(
        '[data-plan-results]',
      );
      // The region stays, so a screen reader hears its new content.
      results.replaceChildren(...next.childNodes);
    } catch (error) {
      if (error.name !== 'AbortError') failure(search.closest('[data-offer]'));
    } finally {
      if (planRequest === request) {
        planRequest = null;
        busy(results, false);
      }
    }
  };

  root.addEventListener('input', (event) => {
    const search = event.target.closest('[data-plan-search]');
    if (!search) return;
    window.clearTimeout(planTimer);
    planTimer = window.setTimeout(() => searchPlans(search), SEARCH_DELAY_MS);
  });

  root.addEventListener('submit', async (event) => {
    const search = event.target.closest('[data-plan-search]');
    if (search) {
      event.preventDefault();
      searchPlans(search);
      return;
    }
    const action = event.target.closest('form[data-supply-post]');
    if (!action) return;
    event.preventDefault();
    const offer = action.closest('[data-offer]');
    if (offer.getAttribute('aria-busy') === 'true') return;
    const body = new FormData(action);
    if (event.submitter?.name) body.set(event.submitter.name, event.submitter.value);
    busy(offer, true);
    event.submitter?.setAttribute('aria-disabled', 'true');
    try {
      const page = await fetchFragment(action.action, { method: 'POST', body });
      placePanel(offer, page, { focus: '[data-panel-focus]' });
    } catch (error) {
      // Signed out meanwhile, or the offer is gone: this page's own address knows where to go.
      if (error.movedOn) window.location.assign(shownAddress);
      else failure(offer);
    } finally {
      busy(offer, false);
      event.submitter?.removeAttribute('aria-disabled');
    }
  });

  markOpeners(root);
  document.addEventListener('supply:swap', (event) => markOpeners(event.detail.root));
});
