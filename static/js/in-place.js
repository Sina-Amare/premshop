// A form marked data-in-place sends in the background, and the page takes the server's
// answer into <main> instead of reloading, so the customer keeps their place. The server
// answers exactly as it does a plain post; without this script the form posts as before.
// An answer that cannot be read is never posted again: the page loads its own address
// and shows what the server now holds, so a code is not sent twice. Without any answer the
// form stays as the customer filled it in, and says so.
//
// data-in-place may name the address that shows a success, when that is another page: signing in
// goes on to its code this way. data-ahead names a <template>: what the answer will open is shown
// the moment the form is sent, with the line that says it is on its way, and the answer takes its
// place. A part that grows or shrinks does so softly, so nothing below it jumps.
(function () {
  'use strict';
  if (!window.fetch || !window.DOMParser || !Element.prototype.replaceChildren) return;

  var SAID = '[role=alert], [role=status], .form-error, .form-ok, .field__error';

  var still = window.matchMedia('(prefers-reduced-motion: reduce)');
  var here = location.pathname;

  function reload() {
    location.replace(location.pathname + location.search);
  }

  function spoken(root) {
    return Array.prototype.find.call(root.querySelectorAll(SAID), function (el) {
      return !el.closest('[hidden]') && el.textContent.trim();
    });
  }

  function grow(part, from) {
    var to = part.offsetHeight;
    if (Math.abs(to - from) < 2 || still.matches || !part.animate) return;
    // While the height moves, the browser would hold on to what stands below the part and pull the
    // whole page along.
    var root = document.documentElement;
    function free() { root.style.overflowAnchor = ''; }
    root.style.overflowAnchor = 'none';
    part.animate(
      [{ height: from + 'px', overflow: 'clip' }, { height: to + 'px', overflow: 'clip' }],
      { duration: 220, easing: 'cubic-bezier(.2, .7, .3, 1)' }
    ).finished.then(free, free);
  }

  // Shows what the answer will open. Returns what puts the form back, for a lost connection.
  function ahead(form) {
    var template = document.getElementById(form.getAttribute('data-ahead'));
    var slot = template && document.getElementById(template.getAttribute('data-slot'));
    // A number or address that is plainly unfinished is refused at once: nothing to wait for.
    if (!slot || !window.readyToSend(form)) return null;
    var old = Array.prototype.slice.call(slot.childNodes);
    var height = slot.offsetHeight;
    slot.replaceChildren(coming(template, form));
    slot.querySelector('[role=status]').focus({ preventScroll: true });
    grow(slot, height);
    return function () { slot.replaceChildren.apply(slot, old); };
  }

  // A template's content, with what the form holds written in.
  function coming(template, form) {
    var content = template.content.cloneNode(true);
    content.querySelectorAll('[data-from]').forEach(function (line) {
      var value = form.elements[line.getAttribute('data-from')].value;
      line.textContent = line.hasAttribute('data-digits')
        ? value.replace(/\d/g, function (digit) { return '۰۱۲۳۴۵۶۷۸۹'[digit]; }) : value;
    });
    return content;
  }

  // `quiet`: another tab or the shop changed it, not this customer here. Nothing is said, and the
  // keyboard stays where it is.
  function swap(html, anchorId, offset, quiet) {
    var next = new DOMParser().parseFromString(html, 'text/html');
    var fresh = next.getElementById('main');
    var current = document.getElementById('main');
    if (!fresh || !current) return false;
    // The shop was updated while this page was open: the new content needs the new styles and
    // scripts, so the whole page is loaded.
    if (next.body.getAttribute('data-release') !== document.body.getAttribute('data-release')) return false;
    // A folded box the customer had open stays open, so what they acted on is still in view.
    // Where the page has the same boxes as before, one without an id is known by its place.
    var boxes = current.querySelectorAll('details');
    var same = boxes.length === fresh.querySelectorAll('details').length;
    var open = [];
    boxes.forEach(function (box, place) { if (box.open && (box.id || same)) open.push(box.id || place); });
    var was = anchorId && document.getElementById(anchorId);
    var height = was ? was.offsetHeight : 0;
    var section = current.querySelector('.order-panel[data-open]');
    var focused = quiet && current.contains(document.activeElement) && document.activeElement.id;
    var typing = quiet && document.activeElement.classList.contains('otp__cell');
    current.replaceChildren.apply(current, Array.prototype.map.call(fresh.childNodes, function (node) {
      return document.importNode(node, true);
    }));
    boxes = current.querySelectorAll('details');
    open.forEach(function (key) {
      var box = typeof key === 'number' ? boxes[key] : document.getElementById(key);
      if (box && box.tagName === 'DETAILS') box.open = true;
    });
    // The section being read stays open too, before anything below is measured or focused.
    if (section && window.openSection) window.openSection(section.id);
    if (next.title) document.title = next.title;
    current.setAttribute('data-stamp', fresh.getAttribute('data-stamp') || '');
    if (quiet) {
      var back = focused && document.getElementById(focused);
      if (back) back.focus({ preventScroll: true });
      document.dispatchEvent(new CustomEvent('content:replaced', { detail: { root: current, quiet: true, typing: typing } }));
      return true;
    }
    // What was acted on may be gone, as after a cancellation: an order's card then says so.
    var kept = anchorId && document.getElementById(anchorId);
    var news = kept ? null : document.getElementById('order-next-title');
    var anchor = kept || news || current;
    // The part the customer acted on stays where it was on the screen: at once, not in a glide,
    // or what is measured next is where things no longer are.
    if (offset !== null) window.scrollBy({ top: anchor.getBoundingClientRect().top - offset, behavior: 'instant' });
    // The answer is said beside the form or, for a refusal, at the top of the page.
    var said = spoken(anchor) || spoken(current);
    var target = said || anchor;
    if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
    target.focus({ preventScroll: true });
    // Does nothing while it is in view; its scroll margin keeps it clear of the fixed header.
    if (said || news) target.scrollIntoView({ block: 'nearest', behavior: 'instant' });
    document.dispatchEvent(new CustomEvent('content:replaced', { detail: { root: current } }));
    if (was) grow(anchor, height);
    return true;
  }

  // A redirect is not followed here: fetching the page it leads to would use up the notice
  // written for the customer. The page's own address shows what a post changed; when that is
  // redirected too, to sign in, the browser goes there itself and the notice is still to be read.
  function load(url, init) {
    return fetch(url, Object.assign({ credentials: 'same-origin', cache: 'no-store', redirect: 'manual' }, init));
  }

  function settle(response, anchorId, offset, url) {
    if ((response.headers.get('content-type') || '').indexOf('text/html') !== 0) return false;
    return response.text().then(function (html) {
      // Another page's content takes its address with it, so a reload and Back do what they say.
      if (url && new URL(url, location.href).pathname !== here) {
        history.pushState({ inPlace: true }, '', url);
        here = location.pathname;
      }
      return swap(html, anchorId, offset);
    });
  }

  function refresh(url, anchorId, offset) {
    return load(url).then(function (response) { return settle(response, anchorId, offset, url); });
  }

  window.addEventListener('popstate', function () { if (location.pathname !== here) location.reload(); });

  function finish(done) {
    return done.then(function (shown) { if (!shown) reload(); }).catch(reload);
  }

  function place(element) {
    var holder = element && element.parentElement && element.parentElement.closest('[id]');
    return holder ? [holder.id, holder.getBoundingClientRect().top] : [null, null];
  }

  // Safari before 15.4 names no submitter, so the button pressed is remembered from its click.
  var pressed = null;
  document.addEventListener('click', function (event) {
    pressed = event.target.closest
      ? event.target.closest('button:not([type=button]):not([type=reset]), input[type=submit]')
      : null;
  }, true);

  // Capture runs before forms.js marks the button busy and before any other handler.
  document.addEventListener('submit', function (event) {
    var form = event.target;
    // Attributes, not form.action or form.method: a control named "action" shadows the property.
    if (!form.matches('form[data-in-place]') || (form.getAttribute('method') || '').toLowerCase() !== 'post') return;
    var by = event.submitter || (pressed && form.contains(pressed) ? pressed : null);
    pressed = null;
    event.preventDefault();
    if (form.hasAttribute('data-sending')) return;
    form.setAttribute('data-sending', '');
    var lost = form.querySelector('[data-lost]');
    if (lost) lost.remove();
    var body = new FormData(form);
    if (by && by.name) body.append(by.name, by.value);
    var at = place(form);
    // After forms.js has marked the button, which is put back with the form if the line drops.
    var putBack = null;
    setTimeout(function () { if (form.hasAttribute('data-sending')) putBack = ahead(form); });
    load(new URL(form.getAttribute('action') || '', location.href).href, { method: 'POST', body: body }).then(function (response) {
      finish(Promise.resolve(response.type === 'opaqueredirect'
        ? refresh(form.getAttribute('data-in-place') || location.href, at[0], at[1])
        : settle(response, at[0], at[1])));
    }, function () {
      form.removeAttribute('data-sending');
      if (putBack) putBack();
      window.freeForm(form);
      form.append(document.getElementById('form-lost').content.cloneNode(true));
      form.lastElementChild.scrollIntoView({ block: 'nearest' });
    });
  }, true);

  // For a script that already sent its own request and only needs the page brought up to date.
  window.inPlace = {
    load: load,
    swap: swap,
    reload: reload,
    grow: grow,
    coming: coming,
    refresh: function (url, anchorId) {
      var anchor = anchorId && document.getElementById(anchorId);
      return finish(refresh(url || location.href, anchor ? anchorId : null,
        anchor ? anchor.getBoundingClientRect().top : null));
    }
  };
})();
