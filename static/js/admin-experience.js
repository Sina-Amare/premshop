document.addEventListener('DOMContentLoaded', () => {
  const jumps = document.querySelector('.panel-section-jumps');
  if (!jumps) return;
  const sections = [...document.querySelectorAll('#product_form > .flex > fieldset, #product_form [id$="-group"]')];
  for (const [index, section] of sections.entries()) {
    const heading = section.querySelector('h2, h3, legend, summary');
    if (!heading) continue;
    section.id ||= `product-section-${index}`;
    section.tabIndex = -1;
    const link = document.createElement('a');
    link.href = `#${section.id}`;
    link.textContent = heading.textContent.trim();
    link.addEventListener('click', () => {
      const details = section.matches('details') ? section : section.querySelector('details');
      if (details) details.open = true;
    });
    jumps.append(link);
  }
  jumps.hidden = !jumps.childElementCount;
});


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
  const guide = () => {
    const specs = form.querySelector('#specs-group');
    if (specs && !specs.querySelector('#spec-placement-note')) {
      const note=document.createElement('p');note.id='spec-placement-note';note.className='placement-note';
      note.textContent=placements['specs.title'][1]+' · '+placements['specs.is_key'][1];specs.prepend(note);
    }
    for (const control of form.querySelectorAll('input[name],textarea[name],select[name]')) {
      if (processed.has(control) || control.name.includes('__prefix__') || control.type === 'hidden') continue;
      const match = /^(plans|specs|sections|questions)-(\d+)-(.+?)(?:_[01])?$/.exec(control.name);
      const model = form.id.replace('_form','');
      const field = match ? `${match[1]}.${match[3]}` : `${model}.${control.name.replace(/_[01]$/,'')}`;
      const placement = placements[field];
      if (!placement) continue;
      processed.add(control);
      if (match?.[1] === 'specs') {
        control.setAttribute('aria-describedby',`${control.getAttribute('aria-describedby') || ''} spec-placement-note`.trim());
      }
      const line=control.closest('.field-line');
      const fieldContainer = line?.querySelector(':scope > .grow') || control.closest('td,.field-box') || control.parentElement;
      if ([...fieldContainer.querySelectorAll(':scope > .placement-note')].some(note => note.dataset.placementField === field)) continue;
      const note = document.createElement('div');note.className='placement-note';
      note.dataset.placementField = field;
      if (match?.[1] !== 'specs') {const explanation = document.createElement('p');explanation.textContent=placement[1];note.append(explanation);}
      if (placement[0]) {
        const label = control.labels?.[0]?.textContent.trim() || control.closest('table')?.querySelectorAll('thead th')[control.closest('td')?.cellIndex]?.textContent.trim() || placement[1];
        const button = document.createElement('button');button.type='button';button.textContent=text.open;button.dataset.snapshotField=control.name;button.setAttribute('aria-label',`${text.open}: ${label}`);
        button.addEventListener('click',()=>open(button,{key:placement[0],field:match ? match[3] : control.name.replace(/_[01]$/,''),label,row:match ? `${match[1]}-${match[2]}` : model==='plan'?'plan':null}));
        note.append(button);
      }
      fieldContainer.append(note);
    }
  };
  form.addEventListener('input',stale);form.addEventListener('change',stale);
  let pending = false;
  new MutationObserver(mutations=>{
    if (mutations.every(m=>[...m.addedNodes,...m.removedNodes].every(n=>n.nodeType===3 || n.classList?.contains('placement-note')))) return;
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
    // The title alone: a sortable header also holds its sort icons, whose names are text.
    const heads = [...table.querySelectorAll('thead th')].map((th) => {
      const title = th.cloneNode(true);
      title.querySelectorAll('.material-symbols-outlined').forEach((icon) => icon.remove());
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
  clearBtn.className = 'order-search-clear';
  clearBtn.setAttribute('aria-label', isPersian ? 'پاک کردن جستجو' : 'Clear search');
  clearBtn.innerHTML = '<span class="material-symbols-outlined" aria-hidden="true">close</span>';
  clearBtn.hidden = !input.value.trim();
  const wrapper = input.parentElement;
  if (wrapper) {
    const shortcut = wrapper.querySelector('kbd')?.closest('div, span');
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

  const showLiveError = () => {
    errorBanner.textContent = isPersian
      ? 'جستجوی زنده انجام نشد. برای بارگذاری کامل نتایج، Enter را بزنید.'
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
      'data-orders-live-tabs',
      'data-orders-live-meta',
      'data-orders-live-results',
      'data-orders-live-pagination',
    ]) {
      const current = document.querySelector(`[${attr}]`);
      const fresh = doc.querySelector(`[${attr}]`);
      if (current && fresh) {
        current.replaceWith(fresh);
      }
    }
    labelResultTables(document);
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
