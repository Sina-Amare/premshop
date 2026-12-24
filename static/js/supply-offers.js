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

  // The parts outside the swapped one that link by it: the row's button, the plan being supplied.
  const applySwaps = (page) => {
    for (const template of page.querySelectorAll('template[data-swap]')) {
      const target = document.getElementById(template.dataset.swap);
      const fresh = template.content.firstElementChild;
      if (!target || !fresh) continue;
      // A reload that only refreshed this part must not drop the keyboard's place in it.
      const held = target.contains(document.activeElement);
      target.replaceWith(fresh);
      markOpeners(fresh.parentElement);
      if (held) {
        fresh.querySelector('[data-offer-open], a[href], button')?.focus({ preventScroll: true });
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
      // «all» is a list's first choice, but in a search box it is a word somebody typed.
      // namedItem: a filter called «length» is not how many fields the form has.
      if (value === 'all' && form.elements.namedItem(name)?.tagName === 'SELECT') continue;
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
      // The section is chosen on its board and the picked offers in their rows; the form only
      // carries them.
      if (!field.name || (field.type === 'hidden' && !['section', 'pick'].includes(field.name))) {
        continue;
      }
      if (field.type === 'checkbox') {
        field.checked = params.getAll(field.name).includes(field.value);
      } else if (field.tagName === 'SELECT') {
        const wanted = params.get(field.name) || 'all';
        if ([...field.options].some((option) => option.value === wanted)) field.value = wanted;
      } else {
        field.value = params.get(field.name) || '';
      }
    }
    showClear();
    document.dispatchEvent(new CustomEvent('supply:filters'));
  };

  // The button at the end of the search is there while something can be cleared.
  const searchBox = form?.elements.q;
  const clearSearch = form?.querySelector('[data-offer-search-clear]');
  const showClear = () => {
    if (clearSearch) clearSearch.hidden = !searchBox.value;
  };

  // The message of a price that cannot be read arrives with the list; its box says so too.
  const markPrices = () => {
    for (const message of form.querySelectorAll('[data-price-filter-error]')) {
      const box = form.querySelector(`[aria-describedby="${message.id}"]`);
      if (message.hidden) box.removeAttribute('aria-invalid');
      else box.setAttribute('aria-invalid', 'true');
    }
  };

  // The button that closes the open filters says how many offers they leave.
  const showButton = form?.querySelector('[data-offer-show]');
  const nameCount = (results) => {
    const pattern = text.showOffersPattern;
    if (showButton && pattern) {
      showButton.textContent = pattern.replace('%(count)s', results.dataset.countDisplay);
    }
  };

  // Loading the address in the browser instead would drop a rate typed but not saved, and with
  // the connection down the whole page. The way to try again is an ordinary link of the list.
  const listFailure = (results, url, push) => {
    const before = results.querySelector('[data-offer-list-failure]');
    const held = before?.contains(document.activeElement);
    before?.remove();
    const note = document.createElement('p');
    note.className = 'offer-panel__error';
    note.dataset.offerListFailure = '';
    note.setAttribute('role', 'alert');
    const retry = document.createElement('a');
    retry.className = 'supplier-link-btn';
    retry.dataset.offerNav = '';
    retry.href = url;
    // The rel is what gives another page of the list its own step in the browser's history.
    if (push) retry.rel = 'next';
    retry.textContent = text.retryLabel;
    note.append(text.listFailed, ' ', retry);
    results.prepend(note);
    if (held) retry.focus({ preventScroll: true });
    // «The next page» is pressed far below the top of the list.
    if (note.getBoundingClientRect().top < coveredTop()) note.scrollIntoView({ block: 'center' });
  };

  // The rate and the refresh lead back here too, to the list as it is now.
  const nameList = (url) => {
    shownAddress = pageAddress();
    for (const field of root.querySelectorAll('input[data-list-url]')) field.value = url;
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
      sectionsOpen = openSections().join(' ');
      applySwaps(page);
      markPrices();
      nameCount(next);
      // A region that arrives with its text is not read out; one that was there and changes is.
      const announcement = root.querySelector('[data-offer-announce]');
      if (announcement) {
        announcement.textContent = next.querySelector('[data-offer-count]')?.textContent.trim() || '';
      }
      window.history[push ? 'pushState' : 'replaceState'](null, '', url);
      nameList(next.dataset.listUrl);
      announceSwap(next);
      return next;
    } catch (error) {
      if (error.movedOn) window.location.assign(url);
      else if (error.name !== 'AbortError') listFailure(current, url, push);
      return null;
    } finally {
      if (listRequest === request) {
        listRequest = null;
        busy(root.querySelector('[data-offer-results]'), false);
      }
    }
  };

  if (form) {
    showClear();
    clearSearch.addEventListener('click', () => {
      searchBox.value = '';
      showClear();
      searchBox.focus();
      loadResults(formUrl());
    });
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (event.submitter && event.submitter === showButton) {
        form.querySelector('[data-offer-more]').open = false;
        const results = root.querySelector('[data-offer-results]');
        results.scrollIntoView({ block: 'start' });
        results.focus({ preventScroll: true });
        return;
      }
      loadResults(formUrl());
    });
    form.addEventListener('input', (event) => {
      if (event.target !== searchBox) return;
      showClear();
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

  /* The sections of one supplier's page, which open and close where they stand */

  const openSections = () =>
    [...root.querySelectorAll('[data-offer-group][open]')].map((group) => group.dataset.offerGroup);
  let sectionsOpen = openSections().join(' ');

  // A closed section arrives without its rows. Until they are here, and if they never come, its
  // link to all of them stands in their place.
  const loadSection = async (group) => {
    const url = group.dataset.offerRows;
    if (!url || group.getAttribute('aria-busy') === 'true') return;
    busy(group, true);
    try {
      const page = await fetchFragment(url);
      const key = group.dataset.offerGroup;
      const [, ...rows] = page.querySelector(`[data-offer-group="${key}"]`).children;
      group.replaceChildren(group.firstElementChild, ...rows);
      delete group.dataset.offerRows;
      announceSwap(group);
    } catch (error) {
      if (error.movedOn) window.location.assign(url);
    } finally {
      busy(group, false);
    }
  };

  root.addEventListener(
    'toggle',
    (event) => {
      const group = event.target;
      if (!group.matches('[data-offer-group]')) return;
      const open = openSections();
      // The browser also says so of a section that arrived open.
      if (open.join(' ') === sectionsOpen) return;
      sectionsOpen = open.join(' ');
      const address = new URL(window.location.href);
      address.hash = '';
      address.searchParams.delete('open');
      for (const key of open.length ? open : ['']) address.searchParams.append('open', key);
      window.history.replaceState(null, '', address);
      nameList(pageAddress());
      if (group.open) loadSection(group);
      // The line that was pressed goes back over the closed section.
      else if (group.getBoundingClientRect().top < coveredTop()) group.scrollIntoView();
    },
    true,
  );

  // On a phone the sections are one line that scrolls sideways, and the chosen one can be
  // outside it.
  const showChosenSection = () => {
    const board = root.querySelector('.offer-sections ul');
    const chosen = board?.querySelector('[aria-current]');
    if (!chosen || board.scrollWidth <= board.clientWidth) return;
    const cell = chosen.getBoundingClientRect();
    const line = board.getBoundingClientRect();
    board.scrollLeft += cell.left + cell.width / 2 - (line.left + line.width / 2);
  };
  showChosenSection();

  /* The way back to a row */

  // An offer linked under «بدون اتصال به پلن» leaves that list, and the way back from its
  // product still names its row. The order the list had is kept for this tab, so the page
  // opens at the row that came after it instead of at the top.
  const ORDER_KEY = 'supply-offers-order';
  const readOrder = () => {
    try {
      return (window.sessionStorage.getItem(ORDER_KEY) || '').split(' ').filter(Boolean);
    } catch {
      return [];
    }
  };
  // A row that left keeps its place behind the one it followed, for as long as the list is the
  // same: browser Back and Forward reload the list without it before its link is pressed.
  const currentOrder = () => {
    const order = [...root.querySelectorAll('[data-offer]')].map((offer) => offer.id);
    const before = readOrder();
    if (!before.some((id) => order.includes(id))) return order;
    before.forEach((id, index) => {
      if (order.includes(id)) return;
      const behind = index ? order.indexOf(before[index - 1]) : -1;
      if (!index || behind >= 0) order.splice(behind + 1, 0, id);
    });
    return order.slice(0, 400);
  };
  window.addEventListener('pagehide', () => {
    try {
      window.sessionStorage.setItem(ORDER_KEY, currentOrder().join(' '));
    } catch {
      // Without the storage the page opens at its top, as it does without this script.
    }
  });

  const openNearMissingRow = () => {
    const asked = window.location.hash.slice(1);
    if (!/^offer-\d+$/.test(asked) || document.getElementById(asked)) return;
    const order = readOrder();
    const place = order.indexOf(asked);
    if (place < 0) return;
    const near = [...order.slice(place + 1), ...order.slice(0, place).reverse()]
      .map((id) => document.getElementById(id))
      .find(Boolean);
    if (!near) return;
    // The address names the row that is there, so a reload opens at it too.
    window.location.replace(`#${near.id}`);
    window.panelMessagesAt?.(near);
  };

  /* One offer's panel */

  const openers = (offer) => offer.querySelectorAll('[data-offer-open]');

  const showPanel = (offer, open) => {
    const slot = offer.querySelector('[data-offer-panel-slot]');
    slot.hidden = !open;
    offer.toggleAttribute('data-open', open);
    for (const opener of openers(offer)) opener.setAttribute('aria-expanded', String(open));
  };

  // What stays on top of the page while it scrolls: the plan being supplied, or the line of a
  // section.
  const coveredTop = () => {
    const bar = document.querySelector('[data-plan-bar-line]') || root.querySelector('.plan-bar');
    if (!bar) return root.querySelector('.offer-group__line')?.offsetHeight || 0;
    const line = bar.getClientRects().length ? bar : bar.closest('.plan-bar');
    return Math.max(0, line.getBoundingClientRect().bottom);
  };

  // The end of a long panel is far below its row, so closing it brings the row back in view.
  const closePanel = (offer, from = null) => {
    showPanel(offer, false);
    (from || openers(offer)[0])?.focus({ preventScroll: true });
    if (offer.getBoundingClientRect().top < coveredTop()) offer.scrollIntoView({ block: 'start' });
  };

  const nextOffer = (offer) => {
    const offers = [...root.querySelectorAll('[data-offer]')].filter(
      (row) => !row.closest('details:not([open])'),
    );
    return offers[offers.indexOf(offer) + 1] || null;
  };

  // On to the next offer: this panel closes, and the next row is there with its button ready.
  const goToNextOffer = (offer) => {
    const next = nextOffer(offer);
    showPanel(offer, false);
    const place = next.getBoundingClientRect();
    if (place.top < coveredTop() || place.bottom > window.innerHeight) {
      next.scrollIntoView({ block: 'start' });
    }
    [...openers(next)].at(-1)?.focus({ preventScroll: true });
  };

  // The answer to a press has to be where the operator looks. Taller or shorter than what it
  // replaced, a new panel can leave its own first line outside the screen.
  const reveal = (offer, node) => {
    node.focus({ preventScroll: true });
    // The next steps stand in the line under the answer.
    const steps = node.nextElementSibling;
    const end = steps?.matches('[data-panel-ways]') ? steps : node;
    if (node.getBoundingClientRect().top < coveredTop()) {
      offer.scrollIntoView({ block: 'start' });
    } else if (end.getBoundingClientRect().bottom > window.innerHeight) {
      end.scrollIntoView({ block: 'nearest' });
    }
  };

  // A panel that opens under the end of the screen looks like a press that did nothing.
  const PANEL_START = 240;
  const makeRoom = (offer) => {
    const place = offer.querySelector('[data-offer-panel-slot]').getBoundingClientRect();
    if (place.top + Math.min(place.height, PANEL_START) > window.innerHeight) {
      offer.scrollIntoView({ block: 'start' });
    }
  };

  // With no product to suggest, the only step left is typing its name. On a touch screen the
  // keyboard would cover the panel, so there the box waits for the press.
  const readySearch = (offer) => {
    if (!offer.querySelector('.plan-choices__empty')) return;
    if (![...openers(offer)].includes(document.activeElement)) return;
    if (!window.matchMedia('(hover: hover)').matches) return;
    offer.querySelector('[data-plan-search] [type="search"]')?.focus({ preventScroll: true });
  };

  // Another open panel still shows the plans and suppliers from before this change.
  const forgetOtherPanels = (offer) => {
    const before = offer.getBoundingClientRect().top;
    for (const other of root.querySelectorAll('[data-offer]')) {
      const slot = other.querySelector('[data-offer-panel-slot]');
      if (other === offer || !slot.hasChildNodes()) continue;
      showPanel(other, false);
      slot.replaceChildren();
    }
    window.scrollBy({ top: offer.getBoundingClientRect().top - before, behavior: 'instant' });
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
    const onward = slot.querySelector('[data-offer-next]');
    if (onward) onward.hidden = !nextOffer(offer);
    announceSwap(slot);
    const target = focus && slot.querySelector(focus);
    if (target) reveal(offer, target);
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
      makeRoom(offer);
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
    const nav = event.target.closest('a[data-offer-nav], .list-pages a');
    if (nav) {
      event.preventDefault();
      // A section keeps what is in the form now, a search still being typed included.
      const { offerSection } = nav.dataset;
      const isSection = offerSection !== undefined;
      if (isSection) form.elements.section.value = offerSection;
      else syncForm(nav.href);
      // Another section or another page is a step of its own for the browser's Back.
      const push = isSection || Boolean(nav.rel || nav.closest('.list-pages'));
      loadResults(isSection ? formUrl() : nav.href, { push }).then(
        (results) => {
          if (!results) return;
          if (results.getBoundingClientRect().top < coveredTop()) {
            results.scrollIntoView({ block: 'start' });
          }
          results.focus({ preventScroll: true });
          showChosenSection();
        },
      );
      return;
    }
    const swap = event.target.closest('a[data-offer-swap]');
    if (swap) {
      event.preventDefault();
      loadPanel(swap.closest('[data-offer]'), swap.href, { focus: '[data-plan-search] [type="search"]' });
      return;
    }
    if (event.target.closest('[data-offer-next]')) {
      goToNextOffer(event.target.closest('[data-offer]'));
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
      makeRoom(offer);
    } else {
      loadPanel(offer, opener.href).then(() => readySearch(offer));
    }
  });

  root.addEventListener('keydown', (event) => {
    const opener = event.target.closest?.('a[data-offer-open]');
    if (opener && event.key === ' ') {
      event.preventDefault();
      opener.click();
    }
    if (event.key === 'Escape') {
      const row = opener?.closest('[data-offer][data-open]');
      if (row) {
        closePanel(row, opener);
        return;
      }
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
      forgetOtherPanels(offer);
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
  openNearMissingRow();
  const firstResults = root.querySelector('[data-offer-results]');
  if (firstResults) nameCount(firstResults);
  // «The next plan» loads this page again. The keyboard goes on from its offers instead of
  // passing the menu and the filters once more for every plan.
  const cameFrom = document.referrer && new URL(document.referrer);
  if (
    firstResults &&
    form?.elements.plan &&
    cameFrom &&
    cameFrom.origin === window.location.origin &&
    cameFrom.pathname === window.location.pathname &&
    new URLSearchParams(cameFrom.search).get('plan') !== form.elements.plan.value
  ) {
    firstResults.focus({ preventScroll: true });
  }
  document.addEventListener('supply:swap', (event) => markOpeners(event.detail.root));
});
