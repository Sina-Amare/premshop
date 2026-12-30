(() => {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const sync = () => {
    document.documentElement.dataset.motion = !reduced.matches && !document.querySelector('dialog[open]') ? 'on' : 'off';
    document.dispatchEvent(new Event('storefront:motion'));
  };
  reduced.addEventListener('change', sync);

  const dialog = document.getElementById('quick-plans');
  if (dialog && typeof dialog.showModal === 'function') {
    const sections = [...dialog.querySelectorAll('[data-quick-product]')];
    const title = dialog.querySelector('#quick-plans-title bdi');
    let opener = null;
    document.querySelectorAll('[data-quick-open]').forEach(button => {
      const section = sections.find(item => item.dataset.quickProduct === button.dataset.quickOpen);
      if (!section) return;
      button.hidden = false;
      button.addEventListener('click', () => {
        opener = button;
        sections.forEach(item => { item.hidden = item !== section; });
        title.textContent = section.dataset.name;
        dialog.showModal();
        dialog.querySelector('.quick-plans__body').scrollTop = 0;
        document.body.classList.add('quick-plans-open');
        sync();
      });
    });
    dialog.querySelector('[data-quick-close]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('keydown', event => {
      if (event.key !== 'Tab') return;
      const controls = [...dialog.querySelectorAll('button,a[href]')].filter(item => !item.disabled && item.getClientRects().length);
      if (event.shiftKey && document.activeElement === controls[0]) { event.preventDefault(); controls.at(-1).focus(); }
      else if (!event.shiftKey && document.activeElement === controls.at(-1)) { event.preventDefault(); controls[0].focus(); }
    });
    let outside = false;
    const isOutside = event => {
      const box = dialog.getBoundingClientRect();
      return event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom;
    };
    dialog.addEventListener('pointerdown', event => { outside = isOutside(event); });
    dialog.addEventListener('click', event => { if (outside && isOutside(event)) dialog.close(); });
    dialog.addEventListener('close', () => {
      document.body.classList.remove('quick-plans-open');
      opener?.focus({preventScroll:true});
      sync();
    });
  }

  // On a phone the full header is a fifth of the screen: it steps aside while
  // the reader scrolls down and comes back as soon as they scroll up.
  const header = document.querySelector('.v-header');
  const phone = matchMedia('(max-width: 760px)');
  let lastY = scrollY;
  let full = 0;
  // An in-page jump lands below the header (scroll-padding), so the header stays for it.
  let jumpUntil = location.hash ? performance.now() + 1500 : 0;
  const jumping = () => { jumpUntil = performance.now() + 1500; };
  addEventListener('hashchange', jumping);
  document.addEventListener('click', event => { if (event.target.closest('a[href*="#"]')) jumping(); });
  // Focus inside the header, a keyboard user or a returned focus, brings it back first.
  header?.addEventListener('focusin', () => header.classList.remove('v-header--away'));
  // Past the header's own height the returning header is one row. Its shape changes only
  // while it cannot be seen: scrolled out on the way down, or hidden for two frames at the
  // very top. The space it gives up is kept as a margin, set in the same frame as the class,
  // so nothing on the page moves. Chrome scores a header that is merely sliding away as
  // visible, hence the visibility switch.
  let reshaping = false;
  const reshape = want => {
    reshaping = true;
    header.style.visibility = 'hidden';
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (document.querySelector('dialog[open]')) {
        header.style.visibility = '';
        reshaping = false;
        return;
      }
      header.style.transition = 'none';
      header.classList.toggle('v-header--compact', want);
      header.style.marginBlockEnd = want ? `${full - header.offsetHeight}px` : '';
      header.style.transition = '';
      requestAnimationFrame(() => {
        header.style.visibility = '';
        reshaping = false;
        setCompact();
      });
    }));
  };
  function setCompact() {
    if (reshaping || !phone.matches || document.querySelector('dialog[open]')) return;
    const compactNow = header.classList.contains('v-header--compact');
    if (compactNow) {
      if (scrollY <= 0) reshape(false);
      return;
    }
    full = header.offsetHeight;
    if (scrollY > full && header.getBoundingClientRect().bottom <= 0) reshape(true);
  }
  header?.addEventListener('transitionend', setCompact);
  // Across the phone breakpoint the phone-only state goes with it.
  phone.addEventListener('change', () => {
    if (phone.matches) return;
    header.classList.remove('v-header--away', 'v-header--compact');
    header.style.marginBlockEnd = '';
  });
  if (header) addEventListener('scroll', () => {
    const y = scrollY;
    if (performance.now() < jumpUntil) { lastY = y; setCompact(); return; }
    if (Math.abs(y - lastY) < 8) { setCompact(); return; }
    const busy = header.contains(document.activeElement) || header.querySelector('details[open]');
    header.classList.toggle('v-header--away', phone.matches && y > lastY && y > header.offsetHeight && !busy);
    setCompact();
    lastY = y;
  }, {passive: true});

  // The product page's index stays under the header, or at the top while the phone header is
  // away; the sections' scroll margins read the same offset. Its entry for the section under
  // it is marked current, and scrolled into the row when the row is wider than the screen.
  const index = document.querySelector('[data-page-index]');
  if (index) {
    const list = index.querySelector('ul');
    const entries = [...list.querySelectorAll('a')]
      .map(link => [link, document.querySelector(link.getAttribute('href'))])
      .filter(([, target]) => target);
    let top = 0, current = null, queued = false;
    const spy = () => {
      queued = false;
      const box = index.getBoundingClientRect();
      index.classList.toggle('pdp__index--stuck', box.top <= top + 1);
      // At the very bottom the last sections may never reach the line, so what is on screen counts.
      const bottom = scrollY + innerHeight >= document.documentElement.scrollHeight - 2;
      const line = bottom ? innerHeight - 1 : top + box.height + 32;
      let found = null;
      for (const [link, target] of entries) if (target.getBoundingClientRect().top <= line) found = link;
      if (found === current) return;
      current?.removeAttribute('aria-current');
      current = found;
      if (!current) return;
      current.setAttribute('aria-current', 'true');
      const row = list.getBoundingClientRect(), entry = current.getBoundingClientRect();
      const shift = entry.left < row.left ? entry.left - row.left - 24 : entry.right > row.right ? entry.right - row.right + 24 : 0;
      if (shift) list.scrollBy({left: shift, behavior: reduced.matches ? 'auto' : 'smooth'});
    };
    const place = () => {
      top = header && !header.classList.contains('v-header--away') ? header.offsetHeight : 0;
      index.parentElement.style.setProperty('--pdp-index-top', `${top}px`);
      spy();
    };
    if (header) new MutationObserver(place).observe(header, {attributes: true, attributeFilter: ['class']});
    addEventListener('resize', place, {passive: true});
    addEventListener('scroll', () => { if (!queued) { queued = true; requestAnimationFrame(spy); } }, {passive: true});
    place();
  }

  // The buy bar repeats the buy box's button while that button is out of sight. It mirrors
  // the button's state and never decides one, so it cannot offer what the box would refuse.
  const bar = document.querySelector('[data-buy-bar]');
  const cta = document.querySelector('.buybox__cta');
  if (bar && cta) {
    const compact = matchMedia('(max-width: 900px)');
    const add = bar.querySelector('button');
    const error = cta.form.querySelector('.cart-add-error');
    let away = false;
    // The checked plan's own row is the source, so the bar shows the price the server rendered.
    const fill = () => {
      const plan = cta.form.querySelector('[name=plan]:checked')?.closest('.plan');
      if (!plan) return;
      bar.querySelector('bdi').textContent = plan.querySelector('.plan__title').textContent;
      bar.querySelector('.price').replaceChildren(...[...plan.querySelectorAll('[data-plan-price] :is(.price__num,.price__cur)')].map(part => part.cloneNode(true)));
    };
    const update = () => {
      fill();
      add.setAttribute('aria-disabled', cta.getAttribute('aria-disabled') ?? 'false');
      bar.hidden = !(compact.matches && away && !cta.disabled && !cta.hidden && cta.textContent.trim() === add.textContent.trim());
      // Scrolled to only when it is out of sight, so the moved focus is never off screen.
      if (bar.hidden && bar.contains(document.activeElement)) (cta.hidden ? cta.form.querySelector('.buybox__cart') : cta)?.focus({preventScroll: !away});
    };
    // The header covers the top of the screen, so the button is in sight only while half of it
    // clears the header. It is away only once it has scrolled up under the header: a button still
    // below the fold has not been passed, and the bar would cover the very options above it.
    // The observer sees the button come and go; a jump from below the fold to past the button
    // crosses no threshold, so scrolling measures it as well. Rebuilt when the layout changes,
    // because the header's height does too.
    let sight, edge = 0;
    const measure = force => {
      const box = cta.getBoundingClientRect();
      const was = away;
      away = Math.min(box.bottom, innerHeight) - Math.max(box.top, edge) < box.height / 2 && box.top < edge;
      if (force || away !== was) update();
    };
    const watch = () => {
      sight?.disconnect();
      edge = header?.offsetHeight ?? 0;
      sight = new IntersectionObserver(() => measure(true), {rootMargin: `-${edge}px 0px 0px`, threshold: 0.5});
      sight.observe(cta);
    };
    watch();
    addEventListener('scroll', () => { if (compact.matches) measure(false); }, {passive: true});
    // Observed afresh after every change: a button shown again where it was reports nothing by itself.
    new MutationObserver(() => { sight.unobserve(cta); sight.observe(cta); })
      .observe(cta, {attributes: true, childList: true, characterData: true, subtree: true});
    phone.addEventListener('change', watch);
    compact.addEventListener('change', watch);
    ['change', 'cart:availability'].forEach(type => cta.form.addEventListener(type, fill));
    document.addEventListener('prices:changed', fill);
    // A refusal is written in the box, out of sight while the bar shows, so the page goes to it.
    new MutationObserver(() => { if (!error.hidden && !bar.hidden) error.scrollIntoView({block: 'center'}); })
      .observe(error, {attributes: true, attributeFilter: ['hidden']});
  }
  sync();
})();

// Sorting a department, and switching or paging the order list, change one part of the page,
// so that part changes in place: the page keeps its scroll, and sorted cards glide to their new
// places. Anything unexpected falls back to the ordinary page load, which still works alone.
(() => {
  if (!window.fetch || !window.DOMParser || !history.pushState) return;
  const LINKS = '.v-dept-page .sort__link, .acct__main .order-tabs a[href], .acct__main .order-actions a[href]';
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const cardKey = card => card.querySelector('.pcard__link')?.getAttribute('href');

  // A department's sort holds the very same cards, so they are moved, never rebuilt: each keeps
  // its offer clock and its options button working.
  const sortCards = next => {
    const grid = document.querySelector('.v-dept-page .grid');
    const sort = document.querySelector('.v-dept-page .sort');
    const nextGrid = next.querySelector('.v-dept-page .grid');
    const nextSort = next.querySelector('.v-dept-page .sort');
    if (!grid || !sort || !nextGrid || !nextSort) return null;
    const cards = new Map([...grid.querySelectorAll(':scope > .pcard')].map(card => [cardKey(card), card]));
    const order = [...nextGrid.querySelectorAll(':scope > .pcard')].map(cardKey);
    if (order.length !== cards.size || !order.every(key => cards.has(key))) return null;
    const moving = [...cards.values()];
    return {
      name: () => moving.forEach((card, i) => { card.style.viewTransitionName = `sorted-card-${i}`; }),
      apply: () => {
        const end = grid.querySelector(':scope > .v-request');
        order.forEach(key => grid.insertBefore(cards.get(key), end));
        sort.replaceWith(document.importNode(nextSort, true));
      },
      clear: () => moving.forEach(card => { card.style.viewTransitionName = ''; }),
    };
  };

  // The order list shows another set of orders: everything under the banner is replaced, and
  // its clocks are registered like a fresh page's.
  const swapOrders = next => {
    const hero = document.querySelector('.acct__main > .acct-hero');
    const nextHero = next.querySelector('.acct__main > .acct-hero');
    if (!hero || !nextHero) return null;
    return {
      name: () => {},
      apply: () => {
        while (hero.nextSibling) hero.nextSibling.remove();
        const part = document.createDocumentFragment();
        for (let node = nextHero.nextSibling; node; node = node.nextSibling) part.append(document.importNode(node, true));
        hero.parentElement.append(part);
        document.dispatchEvent(new Event('prices:updated'));
      },
      clear: () => {},
    };
  };

  let pending = 0;
  let shown = location.search;
  const go = async (url, push, href) => {
    const ticket = ++pending;
    try {
      const response = await fetch(url, {headers: {Accept: 'text/html'}, credentials: 'same-origin'});
      if (!response.ok || new URL(response.url).pathname !== location.pathname) throw new Error('elsewhere');
      const next = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (ticket !== pending) return;
      const change = sortCards(next) || swapOrders(next);
      if (!change) throw new Error('unknown');
      const apply = () => {
        change.apply();
        if (push) history.pushState({inPlace: true}, '', url);
        shown = location.search;
        document.title = next.title;
      };
      if (document.startViewTransition && !reduced.matches) {
        change.name();
        const transition = document.startViewTransition(apply);
        // A transition never holds the page: one still running after a second is cut short.
        const guard = setTimeout(() => transition.skipTransition(), 1000);
        transition.ready.catch(() => {});
        transition.finished.catch(() => {}).finally(() => { clearTimeout(guard); change.clear(); });
        await transition.updateCallbackDone;
      } else apply();
      // Keyboard focus stays on the choice just made, now that its link was redrawn.
      if (href) [...document.querySelectorAll(LINKS)].find(link => link.getAttribute('href') === href)?.focus({preventScroll: true});
    } catch {
      location.assign(url);
    }
  };

  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest(LINKS);
    if (!link || link.target || new URL(link.href).pathname !== location.pathname) return;
    event.preventDefault();
    go(link.href, true, link.getAttribute('href'));
  });
  // Back and forward between these states change them in place too; a change of the #part alone is not one.
  addEventListener('popstate', () => {
    if (location.search === shown || !document.querySelector('.v-dept-page .grid, .acct__main > .acct-hero')) return;
    go(location.href, false, null);
  });
})();

// Enamad's own server draws its seal and often does not answer from abroad, which keeps the tab
// loading for as long as the browser waits. Its code has to stay as issued, so the shop's own copy
// takes the picture's place here.
(() => {
  const picture = document.querySelector('.v-footer__seal img');
  if (!picture) return;
  const settle = () => {
    if (picture.naturalWidth) { picture.classList.add('has-come'); return; }
    picture.removeEventListener('error', settle);
    picture.src = picture.closest('[data-picture]').dataset.picture;
  };
  picture.addEventListener('load', settle);
  picture.addEventListener('error', settle);
  if (picture.complete) settle(); else setTimeout(settle, 5000);
})();
