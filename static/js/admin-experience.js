document.addEventListener('DOMContentLoaded', () => {
  const panel = document.querySelector('.snapshot-panel');
  if (!panel) return;
  const form = document.querySelector('#content-main > form');
  form.before(panel);
  const frame = panel.querySelector('iframe');
  const status = panel.querySelector('[data-snapshot-status]');
  const errors = panel.querySelector('[data-snapshot-errors]');
  const placements = JSON.parse(document.getElementById('field-placements').textContent);
  const text = JSON.parse(document.getElementById('snapshot-text').textContent);
  const processed = new WeakSet();
  const expand = panel.querySelector('[data-snapshot-expand]');
  const narrow = matchMedia('(max-width:1023px)');
  let revision = 0, renderedRevision = -1, sequence = 0, target = null, opener = null, ready = false;
  const stale = () => {revision++;if (ready) status.textContent = text.stale;};
  const modal = () => {
    const full = panel.classList.contains('is-expanded');
    panel.setAttribute('role', full ? 'dialog' : 'region');
    if (full) panel.setAttribute('aria-modal','true');else panel.removeAttribute('aria-modal');
    document.body.classList.toggle('snapshot-modal', !panel.hidden && full);
    if (!panel.hidden && full && !panel.contains(document.activeElement)) panel.querySelector('[data-snapshot-close]').focus();
    frame.contentWindow?.postMessage({type:'snapshot-modal',modal:!panel.hidden && full},'*');
    const content = document.getElementById('content-main');
    for (const child of content.children) if (child !== panel) child.inert = !panel.hidden && full;
    for (const selector of ['#nav-sidebar','#header','#submit-row']) {
      const element = document.querySelector(selector);if (element) element.inert = !panel.hidden && full;
    }
  };
  const highlight = () => {
    if (!target) return;
    const deleted = target.row && form.elements.namedItem(`${target.row}-DELETE`)?.checked;
    frame.contentWindow.postMessage({type:'snapshot-target',...target,empty:deleted ? text.deleted : text.empty},'*');
  };
  const refresh = async () => {
    const request = ++sequence, submitted = revision;
    status.textContent = text.busy;
    panel.setAttribute('aria-busy','true');
    frame.contentWindow?.postMessage({type:'snapshot-clear'},'*');
    try {
      const response = await fetch(panel.dataset.snapshotUrl, {method:'POST',body:new FormData(form),credentials:'same-origin',headers:{'X-CSRFToken':form.querySelector('[name=csrfmiddlewaretoken]').value}});
      const html = await response.text();
      if (request !== sequence) return;
      if (response.status === 422) {errors.innerHTML = html;status.textContent = text.failed;return;}
      if (!response.ok || !response.headers.get('content-type')?.includes('text/html') || response.redirected) throw new Error('Preview unavailable');
      errors.replaceChildren();
      frame.srcdoc = html;
      ready = true;
      renderedRevision = submitted;
      status.textContent = submitted === revision ? text.fresh : text.stale;
    } catch {
      if (request === sequence) status.textContent = text.failed;
    } finally {
      if (request === sequence) panel.removeAttribute('aria-busy');
    }
  };
  const open = (button, destination = null) => {
    opener = button;target = destination;
    panel.hidden = false;
    document.body.classList.add('snapshot-open');
    modal();
    panel.querySelector('[data-snapshot-close]').focus({preventScroll:true});
    if (narrow.matches) panel.scrollIntoView({block:'start'});
    if (!ready || (destination && renderedRevision !== revision)) refresh();else highlight();
  };
  const close = () => {
    panel.hidden = true;modal();document.body.classList.remove('snapshot-open');opener?.focus();
  };
  frame.addEventListener('load', () => {modal();highlight();});
  document.querySelector('[data-snapshot-open]').addEventListener('click', event => open(event.currentTarget));
  panel.querySelector('[data-snapshot-refresh]').addEventListener('click', refresh);
  panel.querySelector('[data-snapshot-close]').addEventListener('click', close);
  expand.addEventListener('click', () => {panel.classList.toggle('is-expanded');expand.setAttribute('aria-pressed',String(panel.classList.contains('is-expanded')));modal();});
  panel.addEventListener('keydown', event => {
    if (event.key === 'Escape') {event.preventDefault();close();}
    if (event.key !== 'Tab' || panel.getAttribute('aria-modal') !== 'true') return;
    const focusable = [...panel.querySelectorAll('button,a,iframe')].filter(e=>!e.hidden && !e.disabled);
    if (event.shiftKey && document.activeElement === focusable[0]) {event.preventDefault();focusable.at(-1).focus();}
    if (!event.shiftKey && document.activeElement === focusable.at(-1)) {event.preventDefault();focusable[0].focus();}
  });
  errors.addEventListener('click', event => {
    const link = event.target.closest('[data-field]');if (!link) return;
    event.preventDefault();close();
    const field = document.getElementById(link.dataset.field);
    if (field) {for (let ancestor = field.parentElement;ancestor;ancestor=ancestor.parentElement) if (ancestor.tagName==='DETAILS') ancestor.open=true;field.scrollIntoView({block:'center'});if (field.tabIndex<0) field.tabIndex=-1;field.focus();}
  });
  // The sandbox gives the frame an opaque origin: messages to it can name no origin, and its window is the check.
  window.addEventListener('message', event => {
    if (event.source !== frame.contentWindow) return;
    if (event.data?.type === 'snapshot-missing') status.textContent = text.absent;
    if (event.data?.type === 'snapshot-escape') close();
    if (event.data?.type === 'snapshot-tab' && panel.getAttribute('aria-modal') === 'true') {
      const buttons=[...panel.querySelectorAll('header button')];
      (event.data.backward ? buttons.at(-1) : buttons[0]).focus();
    }
  });
  // Each field's way to its place in the preview stands beside its label and
  // shows itself once the pointer or the keyboard is on that field; forty of them at once were
  // the loudest thing on the form. Where the value is used is said once per section, not again
  // under every field that shares the place. The spec table has one of each for all its cells.
  const destinationOf = (control) => {
    if (!control.name || control.type === 'hidden' || control.name.includes('__prefix__')) return null;
    const match = /^(plans|specs|sections|questions)-(\d+)-(.+?)(?:_[01])?$/.exec(control.name);
    const model = form.id.replace('_form','');
    const name = match ? match[3] : control.name.replace(/_[01]$/,'');
    const field = `${match ? match[1] : model}.${name}`;
    const placement = placements[field];
    if (!placement) return null;
    const label = control.labels?.[0]?.textContent.trim().replace(/[\s:*]+$/,'') || control.closest('table')?.querySelectorAll('thead th')[control.closest('td')?.cellIndex]?.textContent.trim() || placement[1];
    return {
      field, explanation: placement[1], stays: placement[2], group: match?.[1],
      target: placement[0] && {key:placement[0],field:name,label,row:match ? `${match[1]}-${match[2]}` : model==='plan'?'plan':null},
    };
  };
  const previewButton = (control, destination) => {
    const button = document.createElement('button');button.type='button';button.className='field-preview';
    button.textContent=text.see;button.dataset.snapshotField=control.name;button.setAttribute('aria-label',`${text.open}: ${destination.target.label}`);button.title=destination.explanation;
    button.addEventListener('click',()=>open(button,destination.target));
    return button;
  };
  const explain = (container, field, words) => {
    const note = document.createElement('p');note.className='placement-note';note.dataset.placementField = field;
    note.textContent=words;container.append(note);
  };
  const guide = () => {
    for (const control of form.querySelectorAll('input[name],textarea[name],select[name]')) {
      if (processed.has(control)) continue;
      const destination = destinationOf(control);
      if (!destination) continue;
      processed.add(control);
      if (destination.group === 'specs') {
        const specs = form.querySelector('#specs-group');
        if (!specs.querySelector('#spec-placement-note')) {
          const note = document.createElement('p');note.id='spec-placement-note';note.className='placement-note';
          note.textContent=placements['specs.title'][1]+' '+placements['specs.is_key'][1];
          specs.querySelector('h2').after(note);note.append(previewButton(control, destination));
        }
        control.setAttribute('aria-describedby',`${control.getAttribute('aria-describedby') || ''} spec-placement-note`.trim());
        continue;
      }
      const line = control.closest('.field-line');
      // A date and its time are two boxes of one field.
      if (!line || line.querySelector('.field-preview,.placement-note')) continue;
      // Last in the line, so Tab reaches the box first and a new form still opens in it; the
      // stylesheet stands it at the end of the label.
      if (destination.target) line.append(previewButton(control, destination));
      const section = control.closest('.form-section') || form;
      section.explained ||= new Set([...section.querySelectorAll('[id$="_helptext"]')].map(help => help.textContent.trim()));
      if (destination.stays && !section.explained.has(destination.explanation)) {
        section.explained.add(destination.explanation);
        explain(line.querySelector(':scope > .grow') || line, destination.field, destination.explanation);
      }
    }
  };
  // With the preview open beside the form, it follows the field being edited. On a phone the
  // two stand one above the other, where following would only move the page.
  form.addEventListener('focusin', event => {
    if (panel.hidden || narrow.matches || !event.target.matches('input,textarea,select')) return;
    const destination = destinationOf(event.target);
    if (!destination?.target || !ready) return;
    target = destination.target;highlight();
  });
  form.addEventListener('input',stale);form.addEventListener('change',stale);
  let pending = false;
  new MutationObserver(mutations=>{
    if (mutations.every(m=>[...m.addedNodes,...m.removedNodes].every(n=>n.nodeType===3 || n.classList?.contains('placement-note') || n.classList?.contains('field-preview')))) return;
    if (pending) return;
    pending=true;queueMicrotask(()=>{pending=false;guide();stale();});
  }).observe(form,{childList:true,subtree:true});
  guide();
  const colour = form.querySelector('[name=brand_colour]');
  const art = form.querySelector('[data-brand-preview]');
  if (colour && art) {
    const picker = art.querySelector('[data-brand-picker]'), error = art.querySelector('[data-brand-error]');
    const update = () => {
      const value = colour.value.trim();
      const valid = !value || /^#[0-9a-f]{6}$/i.test(value);
      error.hidden = valid;colour.setAttribute('aria-invalid',String(!valid));
      if (valid) {art.style.setProperty('--brand',value || '#737373');picker.value=value || '#737373';}
    };
    colour.addEventListener('input',update);
    picker.addEventListener('input',()=>{colour.value=picker.value;colour.dispatchEvent(new Event('input',{bubbles:true}));colour.dispatchEvent(new Event('change',{bubbles:true}));});
    art.querySelector('[data-brand-reset]').addEventListener('click',()=>{colour.value='';colour.dispatchEvent(new Event('input',{bubbles:true}));colour.dispatchEvent(new Event('change',{bubbles:true}));});
    const image = form.querySelector('[name=image]'), clear = form.querySelector('[name="image-clear"]');
    const canvas = art.querySelector('.pcard__art');
    const savedArt = canvas.querySelector('img,.pcard__mono')?.cloneNode(true);
    let blob;
    const updateImage = () => {
      if (blob) { URL.revokeObjectURL(blob); blob = undefined; }
      const file = image?.files[0];
      let content;
      if (file && /^image\/(png|jpeg|webp)$/.test(file.type)) {
        content = document.createElement('img');content.alt = '';
        blob = URL.createObjectURL(file);content.src = blob;
      } else if (!clear?.checked && savedArt) content = savedArt.cloneNode(true);
      else {
        content = document.createElement('span');content.className = 'pcard__mono';
        content.textContent = form.querySelector('[name=name]')?.value.slice(0,1) || '';
      }
      canvas.querySelector('img,.pcard__mono')?.remove();
      canvas.prepend(content);
    };
    image?.addEventListener('change',updateImage);
    clear?.addEventListener('change',updateImage);
    update();
  }
});

// On a phone a list reads as cards, so each cell carries its column's name for the CSS to show.
const labelResultTables = (root = document) => {
  for (const table of root.querySelectorAll('#result_list')) {
    // The title alone: a sortable header also holds its sort icons, whose names are text, and
    // the head of the ticks says what it ticks, which names no cell under it.
    const heads = [...table.querySelectorAll('thead th')].map((th) => {
      const title = th.cloneNode(true);
      title.querySelectorAll('.material-symbols-outlined, .list-select-all').forEach((part) => part.remove());
      return title.textContent.trim();
    });
    for (const row of table.querySelectorAll('tbody tr')) {
      [...row.children].forEach((cell, index) => {
        if (heads[index]) cell.dataset.label = heads[index];
      });
    }
  }
};
document.addEventListener('DOMContentLoaded', () => labelResultTables(document));

// The sidebar is longer than a laptop's screen, and it opened at its top on every page: the
// current page's row was often out of sight. On a phone the list has no height until its
// drawer opens, so the row is brought into view the first time the list has one. The list's end
// fades (admin-experience.css), so a row there is not in view, and it starts with a whole row.
document.addEventListener('DOMContentLoaded', () => {
  const list = document.getElementById('nav-sidebar-apps');
  const row = list?.querySelector('a[aria-current="page"]');
  if (!row || !window.ResizeObserver) return;
  const watch = new ResizeObserver(() => {
    if (!list.clientHeight) return;
    watch.disconnect();
    const {top} = list.getBoundingClientRect();
    const from = (part) => part.getBoundingClientRect().top - top;
    if (from(row) + row.offsetHeight <= list.clientHeight - 32) return;
    list.scrollTop += from(row) - (list.clientHeight - row.offsetHeight) / 2;
    // At the list's own end the last rows come first: a whole row on top would push them back down.
    if (list.scrollTop + list.clientHeight >= list.scrollHeight - 1) return;
    const first = [...list.querySelectorAll('h2, li')].find((part) => from(part) + part.offsetHeight > 0);
    list.scrollTop += from(first);
  });
  watch.observe(list);
});

// Unfold closes the menu whenever the page changes size, not only when the window does. Where a
// scroll bar takes room (Windows), opening the drawer hides the bar, the page grows by its width,
// and the menu closed in the moment it opened; a list that grew behind it closed it too. Unfold also
// takes a window of exactly 1280px for a narrow one. Here the menu follows the one breakpoint the
// styles have, and only when the window crosses it.
document.addEventListener('alpine:init', () => {
  const unfoldTheme = window.theme;
  if (!unfoldTheme) return;
  const wide = matchMedia('(min-width:1280px)');
  const standsOpen = () => wide.matches && localStorage.getItem('sidebarOpen') !== '0';
  window.theme = (...given) => {
    const shell = unfoldTheme(...given);
    const unfoldInit = shell.init;
    delete shell.themeBindings['x-resize.window'];
    return Object.assign(shell, {
      sidebarOpen: standsOpen(),
      sidebarToggle() {
        this.sidebarOpen = !this.sidebarOpen;
        if (wide.matches) localStorage.setItem('sidebarOpen', this.sidebarOpen ? '1' : '0');
      },
      init() {
        unfoldInit.call(this);
        wide.addEventListener('change', () => {
          this.sidebarOpen = standsOpen();
        });
      },
    });
  };
});

// Below 1280px the sidebar is a drawer over the page (templates/admin/nav_sidebar.html). While it is
// open the page behind it takes neither a press nor the focus and does not scroll; the focus goes
// into the drawer and comes back to the menu button. Above that width it is part of the layout.
(() => {
  const drawer = matchMedia('(max-width:1279px)');
  let held = false;
  const visible = (element) => !!element && element.getClientRects().length > 0;
  window.panelDrawer = (open) => {
    const hold = open && drawer.matches;
    if (hold === held) return;
    held = hold;
    document.documentElement.classList.toggle('panel-drawer-open', hold);
    const page = document.getElementById('main');
    if (page) page.inert = hold;
    // Alpine shows the drawer a moment after this runs, and a hidden button takes no focus.
    const focus = (tries) => {
      if (held !== hold) return;
      // Somebody quicker than the drawer keeps the place they went to in it.
      if (hold && document.getElementById('nav-sidebar').contains(document.activeElement)) return;
      const target = document.querySelector(hold ? '.panel-drawer-close' : '.panel-menu-toggle');
      if (visible(target)) target.focus({preventScroll: true});
      else if (tries) requestAnimationFrame(() => focus(tries - 1));
    };
    requestAnimationFrame(() => focus(20));
  };
  // Only a press opens the drawer. A window that narrows (a tablet turned upright) must not pull
  // the focus out of the field being typed in; one that widens lets go of the page.
  drawer.addEventListener('change', () => window.panelDrawer(false));
  // In the capture phase, so an open menu or search inside the drawer is still open when this looks.
  addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || !held) return;
    const inside = document.querySelector('#nav-sidebar [aria-haspopup="true"][aria-expanded="true"]');
    if (inside || visible(document.getElementById('search-input-command'))) return;
    event.preventDefault();
    document.querySelector('.panel-drawer-close')?.click();
  }, true);
})();

// The small menus of the panel close on a press outside them. Escape does the same, also while the
// focus is still on the button that opened one. A box that uses Escape itself has prevented it.
addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !event.defaultPrevented) document.body.click();
});

// A link to a form that waits closed opens it. Newer browsers do this on their own.
const openLinkedPart = () => {
  const part = document.getElementById(location.hash.slice(1));
  const closed = part?.closest('details:not([open])');
  if (!closed) return;
  closed.open = true;
  part.scrollIntoView({block: 'nearest'});
};
document.addEventListener('DOMContentLoaded', openLinkedPart);
addEventListener('hashchange', openLinkedPart);

// «ذخیره شد» is printed at the top of the page. A page that opens further down, at the row or
// the section the operator came back to, takes it there and has it read out there.
window.panelMessagesAt = (place) => {
  const list = document.querySelector('[data-panel-messages]');
  if (!list) return;
  const region = document.createElement('div');
  region.className = 'panel-messages-here';
  region.setAttribute('role', 'status');
  place.prepend(region);
  // A region that arrives with its text is not read out; one that was there and changes is.
  setTimeout(() => {
    region.append(list);
    place.scrollIntoView({block: 'start', behavior: 'instant'});
  }, 60);
};
document.addEventListener('DOMContentLoaded', () => {
  const place = document.getElementById(location.hash.slice(1));
  if (place?.matches('[data-offer],.plan-supplier,#plan-suppliers,#watch-alerts-list,.form-section,.review-queue>li')) window.panelMessagesAt(place);
});

// On a phone the tabs of a list scroll sideways, and the open one could be out of sight.
const showOpenTab = () => {
  const tabs = document.querySelector('.order-queue-tabs');
  const open = tabs?.querySelector('[aria-current="page"]');
  if (!open) return;
  const [frame, tab] = [tabs.getBoundingClientRect(), open.getBoundingClientRect()];
  if (tab.left < frame.left || tab.right > frame.right) {
    tabs.scrollLeft += tab.left + tab.width / 2 - (frame.left + frame.width / 2);
  }
};
document.addEventListener('DOMContentLoaded', showOpenTab);

// Orders queue live search pilot: updates tabs, counts, freshness, results/empty state, and
// pagination together while keeping #searchbar focused and URL state in sync.
document.addEventListener('DOMContentLoaded', () => {
  if (!document.body.matches('.app-orders.model-order.change-list')) return;
  const form = document.getElementById('changelist-search');
  const input = document.getElementById('searchbar');
  if (!form || !input || !window.fetch || !window.DOMParser) return;

  const isPersian = document.documentElement.lang.startsWith('fa');
  const clearBtn = document.createElement('button');
  clearBtn.type = 'button';
  clearBtn.className = 'list-search-clear order-search-clear';
  clearBtn.setAttribute('aria-label', isPersian ? 'پاک کردن جستجو' : 'Clear search');
  clearBtn.innerHTML = '<span class="material-symbols-outlined" aria-hidden="true">close</span>';
  clearBtn.hidden = !input.value.trim();
  const wrapper = input.parentElement;
  if (wrapper) {
    const shortcut = wrapper.querySelector('kbd');
    if (shortcut) shortcut.before(clearBtn);
    else wrapper.append(clearBtn);
  }

  const syncClear = () => {
    clearBtn.hidden = !input.value.trim();
  };

  const errorBanner = document.createElement('p');
  errorBanner.className = 'order-live-search-error';
  errorBanner.setAttribute('data-orders-live-error', '');
  errorBanner.setAttribute('role', 'alert');
  errorBanner.setAttribute('aria-live', 'assertive');
  errorBanner.hidden = true;
  form.after(errorBanner);

  // The count arrives with the new rows, and a region that arrives with its text is not read out.
  const found = document.createElement('p');
  found.className = 'sr-only';
  found.setAttribute('role', 'status');
  form.after(found);

  const showLiveError = () => {
    errorBanner.textContent = isPersian
      ? 'نتیجه‌ی جستجو نرسید. Enter را بزنید تا نتیجه‌ها را ببینید.'
      : 'Live search failed. Press Enter to reload with this search.';
    errorBanner.hidden = false;
  };
  const hideLiveError = () => {
    errorBanner.textContent = '';
    errorBanner.hidden = true;
  };

  let debounceTimer = null;
  let controller = null;
  let requestSeq = 0;

  const buildUrl = (queryValue) => {
    const url = new URL(window.location.href);
    const trimmed = String(queryValue || '').trim();
    if (trimmed) url.searchParams.set(input.name || 'q', trimmed);
    else url.searchParams.delete(input.name || 'q');
    url.searchParams.delete('p');
    return `${url.pathname}${url.search}`;
  };

  const swapRegions = (doc) => {
    for (const attr of [
      'data-orders-live-expiry',
      'data-orders-live-tabs',
      'data-orders-live-results',
      'data-orders-live-pagination',
    ]) {
      const current = document.querySelector(`[${attr}]`);
      const fresh = doc.querySelector(`[${attr}]`);
      if (current && fresh) current.replaceWith(fresh);
    }
    labelResultTables(document);
    showOpenTab();
    found.textContent = document.querySelector('.list-count, .order-queue-empty > :first-child')?.textContent.trim() || '';
  };

  const fetchAndSwap = async (targetUrl, { pushHistory = false } = {}) => {
    const seq = ++requestSeq;
    if (controller) controller.abort();
    controller = typeof AbortController === 'function' ? new AbortController() : null;
    form.setAttribute('aria-busy', 'true');
    try {
      const resp = await fetch(targetUrl, {
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        signal: controller ? controller.signal : undefined,
      });
      if (seq !== requestSeq) return;
      if (!resp.ok) {
        showLiveError();
        return;
      }
      const html = await resp.text();
      if (seq !== requestSeq) return;
      const doc = new DOMParser().parseFromString(html, 'text/html');
      if (!doc.querySelector('[data-orders-live-results]')) {
        showLiveError();
        return;
      }
      hideLiveError();
      swapRegions(doc);
      try {
        if (pushHistory) window.history.pushState(null, '', targetUrl);
        else window.history.replaceState(null, '', targetUrl);
      } catch {
        // Ignore history restrictions.
      }
    } catch (err) {
      if (seq !== requestSeq) return;
      if (err && err.name === 'AbortError') return;
      showLiveError();
    } finally {
      if (seq === requestSeq) form.removeAttribute('aria-busy');
    }
  };

  const scheduleSearch = (delayMs = 250) => {
    syncClear();
    if (debounceTimer !== null) window.clearTimeout(debounceTimer);
    debounceTimer = window.setTimeout(() => {
      debounceTimer = null;
      fetchAndSwap(buildUrl(input.value), { pushHistory: false });
    }, delayMs);
  };

  input.addEventListener('input', () => scheduleSearch(250));
  // Let Enter fall back to normal form submission after cancelling any pending live fetch.
  form.addEventListener('submit', () => {
    if (debounceTimer !== null) {
      window.clearTimeout(debounceTimer);
      debounceTimer = null;
    }
    if (controller) {
      controller.abort();
      controller = null;
    }
    hideLiveError();
  });
  clearBtn.addEventListener('click', () => {
    input.value = '';
    syncClear();
    input.focus();
    if (debounceTimer !== null) {
      window.clearTimeout(debounceTimer);
      debounceTimer = null;
    }
    fetchAndSwap(buildUrl(''), { pushHistory: false });
  });
  document.addEventListener('click', (event) => {
    const clearLink = event.target.closest('[data-orders-clear-search]');
    if (!clearLink) return;
    event.preventDefault();
    input.value = '';
    syncClear();
    input.focus();
    fetchAndSwap(buildUrl(''), { pushHistory: false });
  });
  window.addEventListener('popstate', () => {
    const params = new URLSearchParams(window.location.search);
    input.value = params.get(input.name || 'q') || '';
    syncClear();
    fetchAndSwap(`${window.location.pathname}${window.location.search}`, { pushHistory: false });
  });
});

// An icon-only link (the «+» beside a list's title) said only «add» to a screen reader; its
// tooltip already holds the action in Persian.
document.addEventListener('DOMContentLoaded', () => {
  for (const link of document.querySelectorAll('a[title]:not([aria-label])')) {
    const icon = link.querySelector('.material-symbols-outlined');
    if (icon && link.textContent.trim() === icon.textContent.trim()) {
      link.setAttribute('aria-label', link.title);
      icon.setAttribute('aria-hidden', 'true');
    }
  }
});

// Unfold's menu beside a related record (a product's category) opens from a <div> no key reached.
// Its name is what the menu holds; the menu itself is drawn at the end of the page.
document.addEventListener('DOMContentLoaded', () => {
  for (const opener of document.querySelectorAll('[x-ref^="relatedWidgetWrapper"]')) {
    const links = opener.nextElementSibling?.content?.querySelectorAll('a') || [];
    const menu = () =>
      document.getElementById(opener.getAttribute('x-ref').replace('relatedWidgetWrapper', 'related-widget-wrapper-'));
    // Alpine shows the menu a moment after the press, and a hidden link takes no focus.
    const enter = (tries) => {
      const first = menu()?.querySelector('a[href]');
      if (first?.checkVisibility()) first.focus();
      else if (tries) requestAnimationFrame(() => enter(tries - 1));
    };
    opener.tabIndex = 0;
    opener.setAttribute('role', 'button');
    opener.title = [...links].map((link) => link.title).join(document.dir === 'rtl' ? '، ' : ', ');
    opener.setAttribute('aria-label', opener.title);
    opener.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      opener.click();
      enter(20);
    });
    addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && menu()?.contains(document.activeElement)) opener.focus();
    }, true);
  }
});

// A page made by sending a form (a preview, a confirmation, a refusal) leaves an ordinary address in
// the history: coming back to it opens the page again instead of the browser's «send this form
// again?». The mark holds another address where the page was sent to one that cannot be opened.
document.addEventListener('DOMContentLoaded', () => {
  const page = document.querySelector('[data-posted]');
  if (page) history.replaceState(null, '', page.dataset.posted || location.href);
});

// A refused form comes back as a whole page that starts at its top, with the reason far below. The
// mark is on that reason, or on the first box it is about: the reader starts there. In an order's own
// forms Django marks each refused box itself, so the first of those is where the correcting starts.
document.addEventListener('DOMContentLoaded', () => {
  const target =
    document.querySelector('[data-focus-on-load]') ||
    document.querySelector('.order-payment-form [aria-invalid="true"]');
  if (!target) return;
  target.focus({ preventScroll: true });
  target.scrollIntoView({ block: 'center' });
});
