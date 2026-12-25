// A form marked data-in-place sends in the background, and the page takes the server's
// answer into <main> instead of reloading, so the customer keeps their place. The server
// answers exactly as it does a plain post; without this script the form posts as before.
// An answer that cannot be read is never posted again: the page loads its own address
// and shows what the server now holds, so a code is not sent twice. Without any answer the
// form stays as the customer filled it in, and says so.
(function () {
  'use strict';
  if (!window.fetch || !window.DOMParser || !Element.prototype.replaceChildren) return;

  var SAID = '[role=alert], [role=status], .form-error, .form-ok, .field__error';

  function reload() {
    location.replace(location.pathname + location.search);
  }

  function spoken(root) {
    return Array.prototype.find.call(root.querySelectorAll(SAID), function (el) {
      return !el.hidden && el.textContent.trim();
    });
  }

  function swap(html, anchorId, offset) {
    var next = new DOMParser().parseFromString(html, 'text/html');
    var fresh = next.getElementById('main');
    var current = document.getElementById('main');
    if (!fresh || !current) return false;
    // A folded box the customer had open stays open, so what they acted on is still in view.
    var open = Array.prototype.map.call(current.querySelectorAll('details[id][open]'), function (box) {
      return box.id;
    });
    current.replaceChildren.apply(current, Array.prototype.map.call(fresh.childNodes, function (node) {
      return document.importNode(node, true);
    }));
    open.forEach(function (id) {
      var box = document.getElementById(id);
      if (box && box.tagName === 'DETAILS') box.open = true;
    });
    if (next.title) document.title = next.title;
    var anchor = (anchorId && document.getElementById(anchorId)) || current;
    // The part the customer acted on stays where it was on the screen.
    if (offset !== null) window.scrollBy(0, anchor.getBoundingClientRect().top - offset);
    // The answer is said beside the form or, for a refusal, at the top of the page.
    var said = spoken(anchor) || spoken(current);
    var target = said || anchor;
    if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
    target.focus({ preventScroll: true });
    if (said) {
      var box = said.getBoundingClientRect();
      if (box.top < 0 || box.bottom > window.innerHeight) said.scrollIntoView({ block: 'nearest' });
    }
    document.dispatchEvent(new CustomEvent('content:replaced', { detail: { root: current } }));
    return true;
  }

  // A redirect is not followed here: fetching the page it leads to would use up the notice
  // written for the customer. The page's own address shows what a post changed; when that is
  // redirected too, to sign in, the browser goes there itself and the notice is still to be read.
  function load(url, init) {
    return fetch(url, Object.assign({ credentials: 'same-origin', cache: 'no-store', redirect: 'manual' }, init));
  }

  function settle(response, anchorId, offset) {
    if ((response.headers.get('content-type') || '').indexOf('text/html') !== 0) return false;
    return response.text().then(function (html) { return swap(html, anchorId, offset); });
  }

  function refresh(url, anchorId, offset) {
    return load(url).then(function (response) { return settle(response, anchorId, offset); });
  }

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
    var busy = form.querySelector('button[data-busy]');
    var label = busy && busy.textContent;
    var body = new FormData(form);
    if (by && by.name) body.append(by.name, by.value);
    var at = place(form);
    load(new URL(form.getAttribute('action') || '', location.href).href, { method: 'POST', body: body }).then(function (response) {
      finish(Promise.resolve(response.type === 'opaqueredirect'
        ? refresh(location.href, at[0], at[1])
        : settle(response, at[0], at[1])));
    }, function () {
      form.removeAttribute('data-sending');
      if (busy) { busy.disabled = false; busy.textContent = label; }
      form.append(document.getElementById('form-lost').content.cloneNode(true));
      form.lastElementChild.scrollIntoView({ block: 'nearest' });
    });
  }, true);

  // For a script that already sent its own request and only needs the page brought up to date.
  window.inPlace = {
    refresh: function (url, anchorId) {
      var anchor = anchorId && document.getElementById(anchorId);
      return finish(refresh(url || location.href, anchor ? anchorId : null,
        anchor ? anchor.getBoundingClientRect().top : null));
    }
  };
})();
