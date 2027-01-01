(function () {
  var form = document.querySelector('.buybox__form');
  if (!form) return;
  var qtyRow = form.querySelector('#qty-row');
  var qty = form.querySelector('#qty');
  var asks = form.querySelector('#asks-hint');
  var telegram = form.querySelector('#telegram-note');
  var selection = form.querySelector('.buybox__selection');
  var submit = form.querySelector('.buybox__cta');
  var cartLink = form.querySelector('.buybox__cart');
  var limit = form.querySelector('#qty-limit');
  // With one option the summary would only repeat it.
  var single = form.querySelectorAll('input[name=plan]').length < 2;
  function currentPlan() { return form.querySelector('input[name=plan]:checked'); }
  // The field is text, so Persian digits stay until input-format.js has run, after this script's own listeners.
  function typed() {
    return parseInt(qty.value.replace(/[۰-۹٠-٩]/g, function (d) { var c = d.charCodeAt(0); return c - (c >= 0x6F0 ? 0x6F0 : 0x660); }), 10);
  }
  function steppers(max) {
    form.querySelectorAll('.stepper__btn').forEach(function (button) {
      button.disabled = +button.dataset.step > 0 ? typed() >= max : typed() <= 1;
    });
  }
  // An empty or out-of-range count becomes the nearest one the plan allows, so the server never has to refuse it.
  function settle() {
    if (qty.disabled) return;
    var count = typed();
    qty.value = String(isNaN(count) || count < 1 ? 1 : Math.min(count, parseInt(qty.max, 10) || 1));
  }

  function applyPlan(event) {
    var plan = currentPlan();
    if (!plan || plan.disabled) {
      if (submit) { submit.disabled = form.hasAttribute('data-snapshot'); submit.setAttribute('aria-disabled', 'true'); submit.hidden = false; submit.textContent = 'ناموجود'; }
      if (selection) selection.hidden = true;
      if (cartLink) cartLink.hidden = true;
      if (qtyRow && qty) {
        if (qtyRow.contains(document.activeElement) && submit) submit.focus({preventScroll:true});
        qtyRow.hidden = true;
        qty.disabled = true;
      }
      if (limit) limit.hidden = true;
      if (asks) asks.hidden = true;
      if (telegram) telegram.hidden = true;
      return;
    }
    var row = plan.closest('.plan');
    var parts = row.querySelectorAll('[data-plan-price] .price__num, [data-plan-price] .price__cur');
    var title = row.querySelector('.plan__title').textContent;
    var key = title + Array.from(parts).map(function (part) { return part.textContent; }).join('|');
    if (selection && selection.dataset.value !== key) {
      selection.querySelector('[data-selected-title]').textContent = title;
      var price = selection.querySelector('[data-selected-price]');
      price.replaceChildren();
      parts.forEach(function (part) {
        price.appendChild(part.cloneNode(true));
      });
      selection.dataset.value = key;
      selection.hidden = single;
    }
    if (selection && selection.hidden !== single) selection.hidden = single;
    var max = parseInt(plan.getAttribute('data-max'), 10) || 0;
    if (submit && !form.hasAttribute('data-snapshot')) {
      var pending = form.dataset.pending === 'true';
      var full = max < 1 && +plan.dataset.inCart > 0;
      var focused = document.activeElement === submit;
      submit.disabled = false;
      submit.setAttribute('aria-disabled', String(pending || max < 1));
      submit.hidden = full && !pending;
      submit.textContent = max > 0 || full ? 'افزودن به سبد خرید' : 'ناموجود';
      if (cartLink) {
        cartLink.hidden = !full || pending;
        if (focused && submit.hidden) cartLink.focus({preventScroll:true});
      }
    }
    if (qtyRow && qty) {
      qtyRow.hidden = max < 2 && !qtyRow.contains(document.activeElement) && (max === 0 || (typed() || 1) <= 1);
      qty.disabled = max < 1;
      qty.max = String(Math.max(1, max));
      if (event && event.type === 'change') settle();
      steppers(max);
      if (limit) {
        var text = max > 0 ? 'تا ' + String(max).replace(/\d/g, function (d) { return '۰۱۲۳۴۵۶۷۸۹'[d]; }) + ' عدد می‌توانید بخرید.' : 'بیشتر از این نمی‌توانید بخرید.';
        if (limit.textContent !== text) limit.textContent = text;
        limit.hidden = qtyRow.hidden && max > 0;
      }
    }
    if (asks) {
      var question = plan.getAttribute('data-asks') || '';
      asks.textContent = question ? 'برای فعال‌سازی، ' + question + ' را از شما می‌خواهیم.' : '';
      asks.hidden = !question;
    }
    if (telegram) telegram.hidden = !plan.hasAttribute('data-telegram');
    // Where the plans differ in their warranty, delivery or notes, the page says the chosen one's.
    document.querySelectorAll('[data-plan-terms]').forEach(function (block) {
      block.hidden = block.dataset.planTerms.split(' ').indexOf(plan.value) < 0;
    });
  }

  form.querySelectorAll('input[name=plan]').forEach(function (radio) {
    radio.addEventListener('change', applyPlan);
  });
  document.addEventListener('prices:changed', applyPlan);
  form.addEventListener('cart:availability', applyPlan);
  if (qty) {
    qty.addEventListener('input', applyPlan);
    // Only the steppers follow: hiding the row here would move the button this blur was caused by clicking.
    qty.addEventListener('change', function () { settle(); steppers(parseInt(qty.max, 10) || 1); });
    form.addEventListener('submit', settle, true);
  }
  form.querySelectorAll('.stepper__btn').forEach(function (button) {
    button.addEventListener('click', function () {
      if (!qty) return;
      var next = (typed() || 1) + parseInt(button.getAttribute('data-step'), 10);
      qty.value = String(Math.min(Math.max(next, 1), parseInt(qty.max, 10) || 1));
      applyPlan();
    });
  });
  // When its button is past the window's end, the box sticks higher, to show it (input.css).
  var box = document.querySelector('.pdp__buy');
  if (box && window.ResizeObserver) {
    new ResizeObserver(function () {
      var button = submit && submit.offsetHeight ? submit : cartLink;
      if (!button) return;
      var height = button.getBoundingClientRect().bottom - box.getBoundingClientRect().top;
      box.style.setProperty('--buy-h', Math.max(0, height) + 'px');
    }).observe(box);
  }
  applyPlan();
  // Coming back to the page, the browser restores the choice only after this script.
  window.addEventListener('pageshow', applyPlan);
})();

// A picture, large: one beside a feature, or the maker's own price page. Without this, or in a new tab,
// its link opens the file.
(function () {
  var sheet = document.getElementById('picture-sheet');
  if (!sheet || !sheet.showModal) return;
  var body = sheet.querySelector('.picture-sheet__body');
  document.addEventListener('click', function (event) {
    // Links only: the Enamad seal in the footer keeps its spare picture under the same name.
    var link = event.target.closest('a[data-picture]');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey) return;
    event.preventDefault();
    var small = link.querySelector('img');
    var image = small ? small.cloneNode() : new Image();
    image.className = small && small.naturalHeight > small.naturalWidth ? 'is-tall' : '';
    image.loading = 'eager';
    image.src = link.href;
    image.alt = sheet.querySelector('p').textContent = link.dataset.picture;
    body.replaceChildren(image);
    sheet.showModal();
    document.body.classList.add('quick-plans-open');
    body.scrollTop = 0;
    // Wider than a phone: its middle first.
    body.scrollLeft = (body.clientWidth - body.scrollWidth) / 2;
  });
  sheet.querySelector('button').addEventListener('click', function () { sheet.close(); });
  // A click beside the sheet lands on the dialog itself: its children fill it.
  sheet.addEventListener('click', function (event) { if (event.target === sheet) sheet.close(); });
  sheet.addEventListener('close', function () { document.body.classList.remove('quick-plans-open'); });
})();
