// The page of one order. Each of its forms (data-swap) is sent from where it stands, and the part of
// the answer with the same name (data-part) takes its place: a check before recording, a refused
// form, or a secret that was just opened. So nothing else on the page is lost or opened twice. Without
// this script each form is a plain one and its answer is a whole page. What was opened or typed is
// held by the page alone: never in an address, a store of the browser or a log.
(() => {
  const order = () => document.querySelector('.order-page[data-version]');
  if (!order()) return;
  const canCopy = Boolean(navigator.clipboard?.writeText);
  const closedForms = new WeakMap();
  let leaving = false;

  const forms = () => [...document.querySelectorAll('form[data-swap]')];
  const boxes = (form) => [...form.elements].filter((box) => box.name && box.type !== 'hidden' && box.type !== 'submit');
  const changed = (box) => {
    if (box.type === 'checkbox' || box.type === 'radio') return box.checked !== box.defaultChecked;
    if (box instanceof HTMLSelectElement) {
      const first = [...box.options].findIndex((option) => option.defaultSelected);
      return box.selectedIndex !== Math.max(first, 0);
    }
    return box.value !== box.defaultValue;
  };
  const holdsTyped = (form) => form.hasAttribute('data-holds-typed') || boxes(form).some(changed);

  // A part that has just come is told to the scripts that read a field as it is typed (the amount in
  // words, the hints of a format), and the reader starts where there is something to read or correct.
  const settle = (part, focuses) => {
    ready(part);
    for (const box of part.querySelectorAll('input[data-money], input[data-format]')) {
      box.dispatchEvent(new Event('change', {bubbles: true}));
    }
    if (!focuses) return;
    const target = part.querySelector('[data-focus-on-load], [aria-invalid="true"]') || part;
    // A plain part takes the focus the pressed button had, or a keyboard would start at the top.
    if (target === part) part.tabIndex = -1;
    target.focus({preventScroll: true});
    if (target === part) return;
    const isBox = target.matches('input, select, textarea');
    target.scrollIntoView({block: isBox ? 'center' : 'nearest'});
  };

  const say = (form, words) => {
    form.querySelector('[data-send-error]')?.remove();
    if (!words) return;
    const line = document.createElement('p');
    line.className = 'delivery-error';
    line.dataset.sendError = '';
    line.setAttribute('role', 'alert');
    form.append(line);
    line.textContent = words;
  };

  // The order has moved on, or its page no longer draws this form: all of it is drawn again. What is
  // typed in the other forms goes over to the new page, but only into the same work on the same
  // product: the new page may have opened another one, and a login must never land in it. Of a form
  // that was only begun the touched boxes go, so the new page's own dates and costs stay.
  const redraw = (fresh, sent) => {
    const old = order();
    for (const form of forms()) {
      if (form === sent || !holdsTyped(form)) continue;
      const again = fresh.querySelector(`form[data-swap="${form.dataset.swap}"]`);
      if (!again || again.getAttribute('action') !== form.getAttribute('action') || again.dataset.work !== form.dataset.work) continue;
      const whole = form.hasAttribute('data-holds-typed');
      again.dataset.holdsTyped = '';
      for (const box of boxes(form)) {
        if (!whole && !changed(box)) continue;
        const same = boxes(again).find((one) => one.name === box.name && (box.type !== 'checkbox' || one.value === box.value));
        if (!same) continue;
        if (box.type === 'checkbox') same.checked = box.checked;
        else same.value = box.value;
      }
      for (let fold = again.closest('details'); fold; fold = fold.parentElement.closest('details')) fold.open = true;
    }
    // An opened value goes over while it is still the same one (data-of). One that was changed
    // meanwhile is closed again: it opens as on any new page, and that reading is logged. One the
    // operator has closed stays closed.
    for (const part of old.querySelectorAll('.order-seen[data-part], .order-reveal[data-part]')) {
      const was = closedForms.get(part) || part;
      const now = fresh.querySelector(`.order-reveal[data-part="${part.dataset.part}"]`);
      if (!now || !was.dataset.of || was.dataset.of !== now.dataset.of) continue;
      if (was.hasAttribute('data-closed')) {
        now.dataset.closed = '';
        now.querySelector('form').removeAttribute('data-auto');
      }
      if (part === was) continue;
      closedForms.set(part, now);
      now.replaceWith(part);
    }
    const answer = old.querySelector('[name=answer]:checked');
    // Chosen for this request and not for the one that may have opened in its place.
    const asked = (page) => page.querySelector('form[data-swap=reject]')?.getAttribute('action');
    const choice = answer && asked(old) === asked(fresh) && !fresh.querySelector('[name=answer]:checked') && fresh.querySelector(`#${answer.id}`);
    if (choice) choice.checked = true;
    old.replaceWith(fresh);
    begin();
    settle(fresh, true);
  };

  const read = async (answer) => new DOMParser().parseFromString(await answer.text(), 'text/html');

  // Recorded. The next page replaces this one, so going back leads to the list and not to a form
  // that is already used. While another form holds typed words, that page is drawn in place instead.
  const goOn = async (form) => {
    const next = new URL(form.dataset.done || location.href, location.href);
    if (!form.dataset.done || !forms().some((other) => other !== form && holdsTyped(other))) {
      leaving = true;
      location.replace(next);
      return;
    }
    const answer = await fetch(next, {cache: 'no-store'});
    const page = await read(answer);
    const fresh = page.querySelector('.order-page[data-version]');
    if (!fresh) {
      leaving = true;
      location.replace(next);
      return;
    }
    history.replaceState(null, '', next);
    redraw(document.adoptNode(fresh), form);
    const told = page.querySelector('[data-panel-messages]');
    document.querySelector('[data-panel-messages]')?.remove();
    if (!told) return;
    order().before(document.adoptNode(told));
    window.panelMessagesAt?.(order());
  };

  const send = async (form, submitter, pressed) => {
    if (form.getAttribute('aria-busy') === 'true') return;
    const body = new URLSearchParams(new FormData(form));
    if (submitter?.name) body.set(submitter.name, submitter.value);
    const button = submitter || form.querySelector('[type=submit]');
    const label = button?.textContent;
    const isReveal = Boolean(form.closest('.order-reveal'));
    form.setAttribute('aria-busy', 'true');
    button?.setAttribute('aria-busy', 'true');
    if (isReveal && button) button.textContent = order().dataset.opening;
    say(form, '');
    let trouble = '';
    try {
      const answer = await fetch(form.action, {method: 'POST', body, redirect: 'manual', cache: 'no-store', credentials: 'same-origin'});
      if (answer.type === 'opaqueredirect') {
        // A reveal never redirects by itself: the session is over or asks for its second factor, and
        // the page that is loaded again says which. Once is enough for one that opens by itself.
        const again = performance.getEntriesByType('navigation')[0]?.type === 'reload';
        if (pressed || !again) {
          if (isReveal) leaving = true;
          if (isReveal) location.reload();
          else await goOn(form);
          return;
        }
        trouble = order().dataset.refused;
      } else {
        const page = await read(answer);
        const fresh = page.querySelector('.order-page[data-version]');
        const name = form.dataset.swap;
        const part = page.querySelector(`[data-part="${name}"]`);
        const moved = fresh && fresh.dataset.version !== order().dataset.version;
        const here = document.querySelector(`[data-part="${name}"]`);
        if (part && here && !moved) {
          document.adoptNode(part);
          if (isReveal) {
            delete here.dataset.closed;
            closedForms.set(part, here);
          }
          here.replaceWith(part);
          settle(part, pressed);
          return;
        }
        if (fresh) {
          redraw(document.adoptNode(fresh), form);
          return;
        }
        trouble = order().dataset.refused;
      }
    } catch {
      trouble = order().dataset.failed;
    } finally {
      form.removeAttribute('aria-busy');
      button?.removeAttribute('aria-busy');
      if (isReveal && button) button.textContent = label;
    }
    say(form, trouble);
  };

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (event.defaultPrevented || !(form instanceof HTMLFormElement) || !form.matches('form[data-swap]')) return;
    event.preventDefault();
    send(form, event.submitter, true);
  });

  document.addEventListener('click', async (event) => {
    const button = event.target.closest?.('.order-page button');
    if (!button) return;
    if (button.hasAttribute('data-close')) {
      const seen = button.closest('[data-part]');
      const closed = closedForms.get(seen);
      if (!closed) return;
      closed.dataset.closed = '';
      seen.replaceWith(closed);
      closed.querySelector('button')?.focus();
    } else if (button.hasAttribute('data-copy')) {
      const words = button.parentElement.querySelector('[data-copy-text]')?.textContent.trim();
      const icon = button.firstElementChild;
      const said = order().querySelector('[data-copied-said]');
      try {
        await navigator.clipboard.writeText(words);
      } catch {
        return; // The text can still be selected by hand.
      }
      if (button.hasAttribute('data-done')) return;
      button.dataset.done = '';
      icon.textContent = 'check';
      said.textContent = order().dataset.copied;
      setTimeout(() => {
        delete button.dataset.done;
        icon.textContent = 'content_copy';
        said.textContent = '';
      }, 1600);
    } else if (button.dataset.text) {
      const box = document.getElementById(button.closest('[data-ready]').dataset.ready);
      box.value = button.dataset.text;
      box.focus();
    }
  });

  // Help for a sum that is not the order's, only once such a sum is there and the typing has paused:
  // shown as the box is left, it moved the button from under the press that left it.
  const figure = (words) => String(words).replace(/[۰-۹]/g, (digit) => '۰۱۲۳۴۵۶۷۸۹'.indexOf(digit)).replace(/[^0-9]/g, '');
  const compare = (box) => {
    const help = box.closest('.order-half')?.querySelector('[data-differs]');
    if (help) help.hidden = !figure(box.value) || figure(box.value) === figure(help.dataset.differs);
  };
  let pause;
  document.addEventListener('input', (event) => {
    if (event.target.name !== 'amount') return;
    clearTimeout(pause);
    pause = setTimeout(compare, 600, event.target);
  });

  const choose = (tabs, chosen) => {
    for (const tab of tabs) {
      const open = tab === chosen;
      tab.setAttribute('aria-selected', String(open));
      tab.tabIndex = open ? 0 : -1;
      document.getElementById(tab.hash.slice(1)).hidden = !open;
    }
  };
  const openTabOf = (id) => {
    const panel = id && document.getElementById(id)?.closest('.order-tab');
    const tabs = [...document.querySelectorAll('.order-tabs [role=tab]')];
    const tab = panel && tabs.find((one) => one.hash === `#${panel.id}`);
    if (tab) choose(tabs, tab);
  };
  addEventListener('hashchange', () => openTabOf(location.hash.slice(1)));

  const makeTabs = () => {
    const nav = document.querySelector('.order-tabs > nav');
    if (!nav) return;
    const tabs = [...nav.querySelectorAll('a')];
    nav.setAttribute('role', 'tablist');
    nav.setAttribute('aria-label', nav.parentElement.getAttribute('aria-label'));
    nav.parentElement.dataset.ready = '';
    for (const tab of tabs) {
      const panel = document.getElementById(tab.hash.slice(1));
      tab.id = `${panel.id}-tab`;
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-controls', panel.id);
      panel.setAttribute('role', 'tabpanel');
      panel.setAttribute('aria-labelledby', tab.id);
      tab.addEventListener('click', (event) => {
        event.preventDefault();
        choose(tabs, tab);
        history.replaceState(null, '', tab.hash);
      });
    }
    nav.addEventListener('keydown', (event) => {
      const at = tabs.indexOf(document.activeElement);
      const onward = getComputedStyle(nav).direction === 'rtl' ? 'ArrowLeft' : 'ArrowRight';
      const to = {
        [onward]: (at + 1) % tabs.length,
        [onward === 'ArrowLeft' ? 'ArrowRight' : 'ArrowLeft']: (at - 1 + tabs.length) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (at < 0 || to === undefined) return;
      event.preventDefault();
      tabs[to].click();
      tabs[to].focus();
    });
    choose(tabs, tabs[0]);
    openTabOf(location.hash.slice(1));
  };

  // What stands beside the work stays in view. One taller than the window stays by its lower end.
  const side = new ResizeObserver(([entry]) => keep(entry.target));
  const keep = (box) => box.style.setProperty('--side-top', `${Math.min(80, innerHeight - box.offsetHeight - 16)}px`);
  addEventListener('resize', () => document.querySelectorAll('[data-order-side]').forEach(keep));

  const ready = (part) => {
    if (canCopy) part.querySelectorAll('[data-copy]').forEach((button) => { button.hidden = false; });
    part.querySelectorAll('[data-close], [data-ready]').forEach((one) => { one.hidden = false; });
    part.querySelectorAll('[name=amount]').forEach(compare);
  };

  // What the open work needs opens by itself, once, and only while somebody is looking.
  const openWhatIsNeeded = () => {
    if (document.visibilityState !== 'visible') return;
    for (const form of document.querySelectorAll('form[data-auto]')) {
      form.removeAttribute('data-auto');
      send(form, null, false);
    }
  };
  document.addEventListener('visibilitychange', openWhatIsNeeded);

  const begin = () => {
    makeTabs();
    ready(order());
    document.querySelectorAll('[data-order-side]').forEach((box) => side.observe(box));
    openWhatIsNeeded();
  };
  begin();

  addEventListener('beforeunload', (event) => {
    if (!leaving && forms().some(holdsTyped)) event.preventDefault();
  });
  // A page the browser kept may show a form that is used and a secret nobody has asked for again.
  addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });
})();
