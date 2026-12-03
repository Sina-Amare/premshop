(() => {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const header = document.querySelector('.v-header');
  if (header) new ResizeObserver(() => {
    const height = Math.ceil(header.getBoundingClientRect().height);
    document.documentElement.style.setProperty('--hdr-h', `${height}px`);
  }).observe(header);

  document.querySelectorAll('.v-mobile-cats, .v-all-menu').forEach(menu => {
    menu.addEventListener('keydown', event => {
      if (event.key === 'Escape' && menu.open) {
        menu.open = false;
        menu.querySelector('summary').focus();
        event.preventDefault();
      }
    });
    document.addEventListener('pointerdown', event => {
      if (!menu.contains(event.target)) menu.open = false;
    });
    menu.querySelectorAll('a').forEach(link => link.addEventListener('click', () => { menu.open = false; }));
  });

  // The product menus: the department list becomes vertical tabs, each showing its own products.
  document.querySelectorAll('[data-directory]').forEach(directory => {
    const list = directory.querySelector('[role=tablist]');
    const tabs = [...list.querySelectorAll('[role=tab]')];
    const panels = tabs.map(tab => document.getElementById(tab.getAttribute('aria-controls')));
    if (!tabs.length || panels.includes(null)) return;
    const select = (chosen, focus = false) => {
      tabs.forEach((tab, i) => {
        const on = i === chosen;
        tab.setAttribute('aria-selected', String(on));
        tab.tabIndex = on ? 0 : -1;
        panels[i].hidden = !on;
      });
      if (focus) tabs[chosen].focus();
    };
    panels.forEach((panel, i) => {
      panel.setAttribute('role', 'tabpanel');
      panel.setAttribute('aria-labelledby', tabs[i].id);
    });
    tabs.forEach((tab, i) => {
      let wait;
      tab.addEventListener('click', () => select(i));
      // A short wait, so a pointer crossing the list on its way to the products changes nothing.
      tab.addEventListener('pointerenter', event => { if (event.pointerType === 'mouse') wait = setTimeout(() => select(i), 90); });
      tab.addEventListener('pointerleave', () => clearTimeout(wait));
    });
    list.addEventListener('keydown', event => {
      const here = tabs.indexOf(document.activeElement);
      const to = {ArrowDown:here + 1, ArrowUp:here - 1, Home:0, End:tabs.length - 1}[event.key];
      if (here < 0 || to === undefined) return;
      event.preventDefault();
      select((to + tabs.length) % tabs.length, true);
    });
    select(Math.max(0, tabs.findIndex(tab => tab.hasAttribute('data-current'))));
    list.hidden = false;
    directory.classList.add('is-tabbed');
  });

  document.querySelectorAll('[data-rail]').forEach((root, index) => {
    const track = root.querySelector('[data-rail-track]');
    const controls = root.querySelector('.v-rail-controls');
    const previous = root.querySelector('[data-rail-prev]');
    const next = root.querySelector('[data-rail-next]');
    const meter = root.querySelector('[data-rail-meter]');
    const cards = [...track.children];
    const rtl = getComputedStyle(track).direction === 'rtl';
    let drag = null, suppressClick = false;
    const position = () => Math.max(0, rtl ? -track.scrollLeft : track.scrollLeft);
    const maximum = () => Math.max(0, track.scrollWidth - track.clientWidth);
    const moveTo = (value, instant = false) => {
      track.scrollTo({left:(rtl ? -1 : 1) * value, behavior:instant || reduced.matches ? 'instant' : 'smooth'});
    };
    const step = direction => {
      const box = track.getBoundingClientRect(), offset = position();
      const points = cards.map(card => {
        const rect = card.getBoundingClientRect();
        return Math.min(maximum(), Math.max(0, offset + (rtl ? box.right - rect.right : rect.left - box.left)));
      });
      const here = position();
      const target = direction > 0 ? points.find(value => value > here + 3) : points.reverse().find(value => value < here - 3);
      moveTo(target === undefined ? (direction > 0 ? maximum() : 0) : target);
    };
    const sync = () => {
      const overflows = maximum() > 3;
      controls.hidden = !overflows;
      track.tabIndex = overflows ? 0 : -1;
      previous.disabled = position() < 3;
      next.disabled = position() >= maximum() - 3;
      track.classList.toggle('is-draggable', overflows);
      if (meter) {
        meter.hidden = !overflows;
        meter.style.setProperty('--rail-progress', String(Math.min(1, (position() + track.clientWidth) / Math.max(1, track.scrollWidth))));
      }
    };
    previous.addEventListener('click', () => step(-1));
    next.addEventListener('click', () => step(1));
    track.addEventListener('scroll', sync, {passive:true});
    track.addEventListener('keydown', event => {
      if (event.target !== track) return;
      const forward = rtl ? 'ArrowLeft' : 'ArrowRight';
      const backward = rtl ? 'ArrowRight' : 'ArrowLeft';
      if (![forward, backward, 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      if (event.key === 'Home') moveTo(0);
      else if (event.key === 'End') moveTo(maximum());
      else step(event.key === forward ? 1 : -1);
    });
    track.addEventListener('dragstart', event => event.preventDefault());
    track.addEventListener('pointerdown', event => {
      suppressClick = false;
      if (event.pointerType === 'mouse' && event.button === 0 && maximum() >= 3) {
        drag = {id:event.pointerId, x:event.clientX, scroll:track.scrollLeft, moved:false};
      }
    });
    track.addEventListener('pointermove', event => {
      if (!drag || drag.id !== event.pointerId) return;
      if (!(event.buttons & 1)) { endDrag(event); return; }
      const delta = event.clientX - drag.x;
      if (!drag.moved && Math.abs(delta) <= 6) return;
      drag.moved = true;
      track.setPointerCapture(event.pointerId);
      track.classList.add('is-dragging');
      event.preventDefault();
      track.scrollLeft = drag.scroll - delta;
    });
    const endDrag = event => {
      if (!drag || drag.id !== event.pointerId) return;
      suppressClick = drag.moved;
      drag = null;
      track.classList.remove('is-dragging');
      setTimeout(() => { suppressClick = false; }, 250);
      sync();
    };
    for (const event of ['pointerup','pointercancel','lostpointercapture']) track.addEventListener(event, endDrag);
    track.addEventListener('click', event => {
      if (suppressClick) { event.preventDefault(); event.stopPropagation(); }
    }, true);
    new ResizeObserver(sync).observe(track);
    document.fonts.ready.then(sync);
    sync();

    // A rail marked data-rail-auto moves on a card every few seconds and rewinds at the end.
    // It holds while pointed at, while a key has moved focus into it, off screen and in a
    // hidden tab; a touch on it or the pause button stops it (WCAG 2.2.2), and it never
    // moves under reduced motion.
    const play = root.hasAttribute('data-rail-auto') && root.querySelector('[data-rail-play]');
    if (!play) return;
    const PAUSE = 4500;
    let stopped = false, pointed = false, focused = false, seen = false;
    let quiet = performance.now() + index * 900; // rails take turns instead of moving as one
    const rest = () => { quiet = performance.now(); };
    const show = () => {
      play.hidden = reduced.matches;
      play.toggleAttribute('data-stopped', stopped);
      play.setAttribute('aria-label', stopped ? 'ادامه‌ی چرخش خودکار' : 'توقف چرخش خودکار');
    };
    const stop = () => { stopped = true; show(); };
    play.addEventListener('click', () => { stopped = !stopped; rest(); show(); });
    root.addEventListener('pointerenter', event => { if (event.pointerType === 'mouse') pointed = true; });
    root.addEventListener('pointerleave', () => { pointed = false; rest(); });
    root.addEventListener('focusin', event => { focused = event.target !== play && event.target.matches(':focus-visible'); });
    root.addEventListener('focusout', event => { if (!root.contains(event.relatedTarget)) { focused = false; rest(); } });
    root.addEventListener('pointerdown', event => {
      if (event.pointerType !== 'mouse' && !play.contains(event.target)) stop();
    });
    track.addEventListener('wheel', event => { if (Math.abs(event.deltaX) > Math.abs(event.deltaY)) stop(); }, {passive:true});
    track.addEventListener('scroll', rest, {passive:true});
    new IntersectionObserver(([entry]) => { seen = entry.isIntersecting; rest(); }, {threshold:.5}).observe(track);
    reduced.addEventListener('change', show);
    show();
    setInterval(() => {
      if (stopped || pointed || focused || !seen || document.hidden || reduced.matches) return;
      if (maximum() < 3 || performance.now() - quiet < PAUSE) return;
      rest();
      if (position() >= maximum() - 3) moveTo(0); else step(1);
    }, 250);
  });
})();
