// The home hero's service showcase: tiles remain real product links without JavaScript,
// and open an inline card below the selected tile's row on click, tap, Enter or Space.
(() => {
  const scene = document.querySelector('[data-hero-scene]');
  if (!scene) return;
  const card = scene.querySelector('[data-showcase-card]');
  const nodes = [...scene.querySelectorAll('[data-showcase-item]')];
  const triggers = nodes.map(node => node.querySelector('[data-showcase-trigger]'));
  if (!card || !nodes.length || triggers.some(t => !t)) return;

  const wideGrid = matchMedia('(min-width: 1051px)');
  const cols = () => (wideGrid.matches ? 4 : 3);
  // Django measures `data-from` seconds from the start of the home request, matching
  // `requestStart` across slow rendering, HTML delivery and deferred script load.
  const nav = performance.getEntriesByType?.('navigation')?.[0];
  const born = nav && nav.requestStart > 0 && nav.requestStart <= performance.now() ? nav.requestStart : 0;
  const elapsed = () => (performance.now() - born) / 1000;

  const steps = nodes.map(node => [...node.querySelectorAll('template[data-from]')]);
  const step = (i, at) => steps[i].filter(t => +t.dataset.from <= at).pop() || steps[i][0];
  const priced = nodes.map((_, i) => steps[i][0]);
  const timed = steps.some(list => list.length > 1);

  let openIndex = -1, visible = false, check = 0;

  const placeCard = () => {
    if (openIndex < 0) return;
    const rowEnd = Math.min(nodes.length - 1, Math.floor(openIndex / cols()) * cols() + cols() - 1);
    if (nodes[rowEnd].nextElementSibling === card) return;
    const focused = card.contains(document.activeElement) ? document.activeElement : null;
    nodes[rowEnd].after(card);
    focused?.focus({ preventScroll: true });
  };

  const reprice = (at = elapsed()) => nodes.forEach((node, i) => {
    const now = step(i, at);
    if (!now || now === priced[i]) return;
    priced[i] = now;
    const nextPrice = () => now.content.querySelector('.po-price').cloneNode(true);
    node.querySelector('.sr-only .po-price')?.replaceWith(nextPrice());
    if (i === openIndex) card.querySelector('.po-price')?.replaceWith(nextPrice());
  });

  const close = restoreFocus => {
    if (openIndex < 0) return;
    const opener = triggers[openIndex];
    openIndex = -1;
    card.hidden = true;
    card.replaceChildren();
    triggers.forEach((t, k) => {
      t.setAttribute('aria-expanded', 'false');
      nodes[k].classList.remove('is-open');
    });
    if (restoreFocus) opener?.focus({ preventScroll: true });
  };

  const open = i => {
    if (i === openIndex) { close(false); return; }
    reprice();
    openIndex = i;
    triggers.forEach((t, k) => {
      const active = k === i;
      t.setAttribute('aria-expanded', String(active));
      nodes[k].classList.toggle('is-open', active);
    });
    const brand = nodes[i].style.getPropertyValue('--brand').trim();
    if (brand) card.style.setProperty('--brand', brand);
    else card.style.removeProperty('--brand');
    card.dataset.dept = nodes[i].dataset.dept || '';
    card.dataset.deptTone = nodes[i].dataset.deptTone || '';
    card.replaceChildren(priced[i].content.cloneNode(true));
    placeCard();
    card.hidden = false;
  };

  const nextWait = at => {
    let soonest = Infinity;
    for (const list of steps) {
      for (const t of list) {
        const from = +t.dataset.from;
        if (from > at && from < soonest) soonest = from;
      }
    }
    return soonest < Infinity ? Math.min(1000, Math.max(10, Math.ceil((soonest - at) * 1000))) : 0;
  };

  const syncTimer = () => {
    if (check) { clearTimeout(check); check = 0; }
    if (!timed || !visible || document.hidden) return;
    const at = elapsed();
    reprice(at);
    const wait = nextWait(at);
    if (wait) check = setTimeout(syncTimer, wait);
  };

  triggers.forEach((trigger, i) => {
    trigger.setAttribute('aria-expanded', 'false');
    trigger.setAttribute('aria-controls', card.id);
    trigger.addEventListener('click', event => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      trigger.focus({ preventScroll: true });
      open(i);
    });
    trigger.addEventListener('keydown', event => {
      if (event.key !== ' ') return;
      event.preventDefault();
      if (!event.repeat) open(i);
    });
  });

  card.addEventListener('click', event => {
    if (event.target.closest('[data-showcase-close]')) close(true);
  });
  scene.addEventListener('keydown', event => {
    if (event.key === 'Escape' && openIndex >= 0) {
      event.preventDefault();
      close(true);
    }
  });
  wideGrid.addEventListener('change', placeCard);
  document.addEventListener('visibilitychange', syncTimer);
  if (timed) {
    reprice();
    new IntersectionObserver(([entry]) => { visible = entry.isIntersecting; syncTimer(); }).observe(scene);
  }
})();
