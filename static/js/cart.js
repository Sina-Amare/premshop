(() => {
  const form = document.querySelector('[data-cart-add]:not([data-snapshot])');
  const cartPage = document.querySelector('[data-cart-revision]');
  const lines = () => [...document.querySelectorAll('[data-cart-plan]')];
  if (!form && !cartPage) return;
  const toast = document.getElementById('cart-toast');
  const announcement = document.getElementById('cart-announcement');
  const successWord = toast.querySelector('.notice__label').textContent;
  const announceSuccess = text => { announcement.textContent = successWord + ' ' + text; };
  const showError = (target, text) => {
    target.querySelector('[data-notice-body]').textContent = text;
    target.hidden = false;
  };
  const positionToast = () => {
    const bottom = document.querySelector('.v-header').getBoundingClientRect().bottom;
    toast.style.setProperty('--toast-top', Math.ceil(Math.max(0, bottom)) + 12 + 'px');
    // On wide screens the toast hangs under the cart icon it reports on.
    const cart = document.querySelector('.v-cart')?.getBoundingClientRect();
    if (cart) toast.style.setProperty('--toast-left', Math.round(Math.max(16, Math.min(innerWidth - toast.offsetWidth - 16, cart.left + cart.width / 2 - toast.offsetWidth / 2))) + 'px');
  };
  new ResizeObserver(positionToast).observe(document.querySelector('.v-header'));
  // The header slides for 200ms when it returns, and a resize observer does not see a transform.
  document.querySelector('.v-header').addEventListener('transitionend', () => { if (!toast.hidden) positionToast(); });
  window.addEventListener('scroll', () => { if (!toast.hidden) positionToast(); }, {passive: true});
  let timer, generation = 0, refreshing = false, cartPending = false;
  const hide = () => {
    if (!toast.matches(':hover') && !toast.contains(document.activeElement)) toast.hidden = true;
  };
  const scheduleHide = () => { clearTimeout(timer); timer = setTimeout(hide, 6500); };
  const show = data => {
    const detail = toast.querySelector('[data-toast-detail]');
    toast.querySelector('[data-toast-title]').textContent = data.title || data.message;
    detail.hidden = !data.item;
    // The product's own mark confirms which item went in; its first letter stands in without one.
    const art = toast.querySelector('.cart-toast__art');
    art.dataset.mono = data.image ? '' : Array.from(data.item || '')[0] || '';
    toast.classList.toggle('cart-toast--art', Boolean(data.image || art.dataset.mono));
    art.querySelector('img').hidden = !data.image;
    if (data.image) art.querySelector('img').src = data.image;
    if (data.item) {
      const [item, option] = [data.item, data.option].map(text => Object.assign(document.createElement('bdi'), {textContent: text}));
      detail.replaceChildren(item, '، ', option);
    }
    // The server words the total from the cart page's own summary; the script only places it.
    Object.assign(toast.querySelector('[data-toast-total]'), {textContent: data.total || '', hidden: !data.total});
    toast.hidden = false;
    positionToast();
    announceSuccess(data.message + (data.total ? ' ' + data.total : ''));
    scheduleHide();
  };
  toast.querySelector('[data-toast-close]').addEventListener('click', () => {
    toast.hidden = true;
    document.querySelector('.v-cart')?.focus({preventScroll: true});
  });
  toast.addEventListener('mouseleave', scheduleHide);
  toast.addEventListener('focusout', scheduleHide);

  const updateStepper = input => {
    const quantity = Number(input.value);
    const controls = input.closest('.cart-quantity');
    controls.querySelector('[data-cart-step="-1"]').disabled = quantity <= 1;
    controls.querySelector('[name=step][value="1"]').disabled = !(quantity >= 1) || quantity >= +input.max;
    const dirty = input.value !== input.defaultValue;
    controls.querySelector('.cart-apply').hidden = !dirty;
    controls.closest('[data-cart-plan]').querySelector('[data-cart-draft]').hidden = !dirty;
  };
  // On the document, so it runs after input-format.js has turned Persian digits into Latin ones.
  document.addEventListener('input', event => {
    if (cartPage && event.target.matches('.cart-quantity input[name=quantity]')) {
      event.target.dataset.editVersion = String(Number(event.target.dataset.editVersion || 0) + 1);
      updateStepper(event.target);
    }
  });

  const updateCart = async (started, message, accepted) => {
    const response = await fetch('/cart/', {cache: 'no-store'});
    if (!response.ok) return false;
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    const fresh = doc.querySelector('[data-cart-revision]');
    if (!fresh || started !== generation) return false;
    const edited = [...cartPage.querySelectorAll('input[name=quantity]')]
      .filter(input => accepted && input.id === accepted.id ?
        (input.dataset.editVersion || '0') !== accepted.version : input.value !== input.defaultValue)
      .map(input => [input.id, input.value]);
    const errors = [...cartPage.querySelectorAll('.cart-line__error:not([hidden])')]
      .map(error => [error.closest('[data-cart-plan]').dataset.cartPlan, error.querySelector('[data-notice-body]').textContent]);
    const active = document.activeElement;
    const focusedLine = active?.closest('[data-cart-plan]');
    const focusId = cartPage.contains(active) ? active.id : '';
    const focusHref = cartPage.contains(active) && active.matches('a[href]') ? active.getAttribute('href') : null;
    const focusSelector = focusedLine && !focusId ? `[data-cart-plan="${focusedLine.dataset.cartPlan}"] ` +
      (active.name === 'step' ? `[name=step][value="${active.value}"]` :
        active.matches('.cart-remove,.cart-apply') ? '.' + active.classList[0] : '') : '';
    cartPage.replaceChildren(...fresh.childNodes);
    cartPage.dataset.cartRevision = fresh.dataset.cartRevision;
    // The rebuilt discount clocks start ticking, as on a fresh page.
    document.dispatchEvent(new Event('prices:updated'));
    edited.forEach(([id, value]) => { const input = document.getElementById(id); if (input) input.value = value; });
    errors.forEach(([id, text]) => {
      const error = cartPage.querySelector(`[data-cart-plan="${Number(id)}"] .cart-line__error`);
      if (error) showError(error, text);
    });
    cartPage.querySelectorAll('.cart-quantity input[name=quantity]').forEach(updateStepper);
    let target = focusHref !== null ? [...cartPage.querySelectorAll('a[href]')].find(link => link.getAttribute('href') === focusHref) :
      focusId ? document.getElementById(focusId) : focusSelector ? cartPage.querySelector(focusSelector) : null;
    if (target?.disabled && focusedLine) target = cartPage.querySelector(`[data-cart-plan="${focusedLine.dataset.cartPlan}"] input[name=quantity]`);
    target?.focus({preventScroll: true});
    if (focusedLine && document.activeElement !== target) {
      const heading = cartPage.querySelector('h1');
      heading.tabIndex = -1;
      heading.focus({preventScroll: true});
    }
    // Only the buyer's own change is a success; a refresh may be the shop's stock-out.
    if (message) announceSuccess(message); else announcement.textContent = 'سبد خرید به‌روز شد.';
    return true;
  };
  const sync = async (data, forceCart = false, message, accepted) => {
    const badge = document.querySelector('.v-cart__count');
    let changed = badge && badge.textContent !== data.count_text;
    if (cartPage) changed ||= cartPage.dataset.cartRevision !== data.revision;
    if (badge && changed) Object.assign(badge, {textContent: data.count_text, hidden: !data.count});
    const cartLink = document.querySelector('.v-cart');
    if (cartLink?.getAttribute('aria-label') !== data.count_label) cartLink?.setAttribute('aria-label', data.count_label);
    if (form) {
      form.querySelectorAll('[name=plan]').forEach(radio => {
        const option = data.options[radio.value];
        radio.dataset.max = option?.max_add || 0;
        radio.dataset.inCart = option?.in_cart || 0;
        radio.disabled = !option?.selectable;
        const row = radio.closest('.plan');
        row.classList.toggle('plan--off', radio.disabled);
        const price = row.querySelector('[data-plan-price]');
        const promotion = row.querySelector('[data-plan-promotion]');
        if (promotion) promotion.hidden = radio.disabled;
        if (price) {
          price.hidden = radio.disabled;
          if (option && radio.dataset.priceKey !== option.price_key) {
            price.innerHTML = option.price_html;
            if (promotion) promotion.innerHTML = option.promotion_html;
            radio.dataset.priceKey = option.price_key;
          }
        }
        const unavailable = row.querySelector('.plan__off');
        if (unavailable) unavailable.hidden = !radio.disabled;
        const monthly = row.querySelector('[data-plan-monthly]');
        if (option && monthly && monthly.dataset.monthlyKey !== option.monthly_key) monthly.outerHTML = option.monthly_html;
        const official = form.querySelector(`[data-official-key][data-plan-terms="${radio.value}"]`);
        // Taken off sale, it has no price of ours to stand beside.
        if (!option && official) { official.replaceChildren(); official.dataset.officialKey = ''; }
        if (option && official && official.dataset.officialKey !== option.official_key) {
          const fresh = document.createElement('template');
          fresh.innerHTML = option.official_html;
          // Which plan is chosen is the page's to know (buybox.js).
          if (fresh.content.firstElementChild) fresh.content.firstElementChild.hidden = official.hidden;
          official.replaceWith(fresh.content);
        }
      });
      if (!form.querySelector('[name=plan]:checked:not(:disabled)')) {
        const first = form.querySelector('[name=plan]:not(:disabled)');
        if (first) first.checked = true;
      }
      const holiday = form.querySelector('[data-holiday]');
      if (holiday) {
        // Nothing to order, nothing to say: the button already reads «ناموجود».
        const closed = form.querySelector('[name=plan]:not(:disabled)') ? data.holiday : '';
        const said = holiday.querySelector('[data-notice-body]');
        if (said.textContent !== closed) said.textContent = closed;
        holiday.hidden = !closed;
      }
      document.dispatchEvent(new Event('prices:updated'));
      form.dispatchEvent(new Event('cart:availability'));
    }
    lines().forEach(line => {
      const option = data.options[line.dataset.cartPlan];
      if (!option) { changed ||= line.dataset.cartMaximum !== '0'; return; }
      changed ||= +line.dataset.cartMaximum !== option.maximum;
      changed ||= line.dataset.cartPrice !== option.price_key;
    });
    if (cartPage && (changed || forceCart)) return await updateCart(generation, message, accepted);
  };
  const refresh = async (forceCart = false) => {
    if (document.hidden || refreshing || cartPending || form?.dataset.pending === 'true') return;
    refreshing = true;
    const started = generation;
    const ids = form ? [...form.querySelectorAll('[name=plan]')].map(radio => radio.value) : lines().map(line => line.dataset.cartPlan);
    const query = new URLSearchParams(ids.map(id => ['plan', id]));
    try {
      const response = await fetch('/cart/availability/?' + query, {headers: {Accept: 'application/json'}, cache: 'no-store'});
      if (response.ok) {
        const data = await response.json();
        if (started === generation) await sync(data, forceCart);
      }
    } catch { /* A stale display cannot bypass the server's stock check. */ }
    finally { refreshing = false; }
  };
  // Safari before 15.4 names no submitter, so the button pressed is remembered from its click.
  let pressed = null;
  cartPage?.addEventListener('click', event => { pressed = event.target.closest('button[type=submit]'); });
  cartPage?.addEventListener('submit', async event => {
    const action = event.target;
    if (!action.matches('.cart-quantity,.cart-remove-form') || !window.fetch) return;
    const submitter = event.submitter ?? (action.contains(pressed) ? pressed : null);
    pressed = null;
    event.preventDefault();
    if (cartPending) return;
    const line = action.closest('[data-cart-plan]');
    const planId = Number(line.dataset.cartPlan);
    const error = line.querySelector('.cart-line__error');
    document.getElementById('cart-action-error').hidden = true;
    error.hidden = true;
    const body = new FormData(action);
    const quantity = action.querySelector('input[name=quantity]');
    const accepted = quantity ? {id:quantity.id, version:quantity.dataset.editVersion || '0'} : null;
    if (submitter?.name) body.append(submitter.name, submitter.value);
    cartPending = true;
    generation += 1;
    cartPage.setAttribute('aria-busy', 'true');
    cartPage.querySelectorAll('button').forEach(button => button.setAttribute('aria-disabled', 'true'));
    let message = '';
    try {
      const response = await fetch(action.action, {method:'POST', body, headers:{Accept:'application/json'}});
      const data = await response.json();
      if (!response.ok) message = data.message || 'ابتدا سبد خرید را دوباره باز کنید و بعد تغییر را انجام دهید.';
      else if (!await sync(data, true, data.message, accepted)) message = 'تغییر ثبت شد. سبد خرید را دوباره باز کنید.';
    } catch {
      message = 'پاسخی از سایت نرسید. پیش از تلاش دوباره، تعداد را در سبد خرید ببینید.';
    } finally {
      cartPending = false;
      cartPage.removeAttribute('aria-busy');
      cartPage.querySelectorAll('button[aria-disabled]').forEach(button => button.removeAttribute('aria-disabled'));
      if (message) {
        await refresh();
        const target = cartPage.querySelector(`[data-cart-plan="${planId}"] .cart-line__error`)
          || document.getElementById('cart-action-error');
        showError(target, message);
      }
    }
  });
  // The product's mark is tossed from the pressed button into the header's cart, which bounces as it lands.
  // A visitor who asked for less motion, or a cart scrolled out of sight, gets the toast alone.
  const fly = (data, from) => new Promise(resolve => {
    const cart = document.querySelector('.v-cart');
    const end = cart?.getBoundingClientRect();
    const start = from?.getBoundingClientRect();
    if (!end?.width || !start?.width || end.bottom < 0 || !document.body.animate
      || matchMedia('(prefers-reduced-motion: reduce)').matches) return resolve();
    const size = 56;
    const mark = Object.assign(document.createElement('span'), {className: 'cart-flight'});
    const body = Object.assign(document.createElement('span'), {className: 'cart-flight__body'});
    mark.setAttribute('aria-hidden', 'true');
    if (data.image) body.append(Object.assign(document.createElement('img'), {src: data.image, alt: ''}));
    else body.textContent = document.querySelector('.pdp__head .tile--mono')?.textContent.trim().slice(0, 1) || '';
    mark.append(body);
    const x0 = start.left + start.width / 2 - size / 2;
    const y0 = start.top + start.height / 2 - size / 2;
    const dx = end.left + end.width / 2 - size / 2 - x0;
    const dy = end.top + end.height / 2 - size / 2 - y0;
    Object.assign(mark.style, {left: x0 + 'px', top: y0 + 'px'});
    document.body.append(mark);
    const time = 780;
    // The top of the arc stays inside the window, however far below the cart the button sits.
    const apex = Math.max(Math.min(0, dy) - 70, 8 - y0);
    // Across at an even pace while it rises above the cart and drops in: two motions make the arc.
    mark.animate([{transform: 'translateX(0)'}, {transform: `translateX(${dx}px)`}], {duration: time, easing: 'cubic-bezier(.4,0,.6,1)', fill: 'forwards'});
    const flight = body.animate([
      {transform: 'translateY(0) scale(1) rotate(0)', easing: 'cubic-bezier(.2,.8,.4,1)'},
      {transform: `translateY(${apex}px) scale(1.12) rotate(-12deg)`, offset: .45, easing: 'cubic-bezier(.6,0,.85,.4)'},
      {transform: `translateY(${dy}px) scale(.3) rotate(10deg)`},
    ], {duration: time, fill: 'forwards'});
    // Decoration only: it settles once, and a paused timeline (a hidden tab) never holds the add back.
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      mark.remove();
      resolve();
      try {
        cart.animate([{transform: 'scale(1)'}, {transform: 'scale(1.3)'}, {transform: 'scale(.92)'}, {transform: 'scale(1)'}], {duration: 420, easing: 'ease-out'});
      } catch { /* the bounce is optional */ }
    };
    flight.onfinish = flight.oncancel = done;
    setTimeout(done, time + 400);
  });
  if (form && window.fetch) form.addEventListener('submit', async event => {
    event.preventDefault();
    if (form.dataset.pending === 'true') return;
    const button = form.querySelector('.buybox__cta');
    if (button.disabled || button.hidden || button.getAttribute('aria-disabled') === 'true') return;
    const error = form.querySelector('.cart-add-error');
    error.hidden = true;
    const body = new FormData(form);
    generation += 1;
    form.dataset.pending = 'true';
    button.setAttribute('aria-disabled', 'true');
    form.setAttribute('aria-busy', 'true');
    const fail = message => showError(error, message);
    try {
      const response = await fetch(form.action, {method: 'POST', body, headers: {Accept: 'application/json'}});
      const data = await response.json();
      if (response.ok) {
        // The item is already in the cart; a failed animation must not report otherwise.
        await fly(data, event.submitter || button).catch(() => {});
        await sync(data);
        show(data);
      } else fail(data.message || 'صفحه را دوباره باز کنید و یک بار دیگر امتحان کنید.');
    } catch {
      fail('پاسخی از سایت نرسید. پیش از افزودن دوباره، سبد خریدتان را باز کنید.');
    } finally {
      form.dataset.pending = 'false';
      form.removeAttribute('aria-busy');
      form.dispatchEvent(new Event('cart:availability'));
      refresh();
    }
  });

  setInterval(refresh, 15000);
  // An ended discount changes the cart's prices now, not at the next poll; the delay covers the seconds the server rounds down.
  if (cartPage) document.addEventListener('deadline:ended', () => setTimeout(refresh, 1500));
  cartPage?.querySelectorAll('.cart-quantity input[name=quantity]').forEach(updateStepper);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
})();
