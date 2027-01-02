// The same customer may have the shop open in several tabs: an email's button opens one, and the
// shop itself changes an order meanwhile. A tab never trusts what it showed before; it asks the
// server again when
//   - a form was answered in another tab of this browser, whichever form it was, and
//   - the customer comes back to a page that shows their own things (data-live), or has a code refused on it.
// The server prints two marks: data-stamp, what <main> holds (apps/core/templatetags/head.py),
// and data-who, whose page it is. data-live="who" follows only the second: a page of sign-in, the
// checkout, and a page that answers a form, whose address would show something else.
// Nothing is replaced while the customer is filling something in.
(function () {
  'use strict';
  if (!window.inPlace) return;
  var NEWS = 'shop-news';   // localStorage: whose page last changed something, and when
  var SENT = 'form-sent';   // sessionStorage: this tab sent a form whose answer it has not shown yet
  var main = document.getElementById('main');
  var who = document.body.getAttribute('data-who');
  var seen = read();
  var last = Date.now();
  var asking = false;
  var again = false;

  // A browser may refuse both stores; the page then only asks when the customer comes back to it.
  function store(use) { try { return use(); } catch (e) { return null; } }
  function read() { return store(function () { return localStorage.getItem(NEWS); }); }

  function busy() {
    // Someone reading with the keyboard keeps their place; the next return asks again. An empty
    // code box is no such place: the page puts the customer there, and a code is often used elsewhere.
    return !!main.querySelector('[data-sending], .code-ahead, dialog[open], :focus-visible:not([id]):not(.otp__cell)')
      || Array.prototype.some.call(main.querySelectorAll('input, textarea, select'), function (field) {
        if (field.type === 'hidden' || field.hidden) return false;
        if (field.type === 'checkbox' || field.type === 'radio') return field.checked !== field.defaultChecked;
        if (field.tagName !== 'SELECT') return field.value !== field.defaultValue;
        return Array.prototype.some.call(field.options, function (option) { return option.defaultSelected && !option.selected; });
      });
  }

  // Signed in or out elsewhere: the forms here carry a token that no longer counts.
  function identity(next) {
    who = next.body.getAttribute('data-who');
    document.body.setAttribute('data-who', who);
    var token = next.querySelector('input[name=csrfmiddlewaretoken]');
    if (token) {
      document.querySelectorAll('input[name=csrfmiddlewaretoken]').forEach(function (input) { input.value = token.value; });
    }
    var account = next.querySelector('.v-account');
    var shown = document.querySelector('.v-account');
    if (account && shown) shown.replaceWith(document.importNode(account, true));
  }

  function check() {
    if (asking) { again = true; return; }
    asking = true;
    last = Date.now();
    var asked = main.firstElementChild;
    window.inPlace.load(location.pathname + location.search).then(function (response) {
      // The address leads somewhere else now: to the account once signed in, to sign-in once out.
      if (response.type === 'opaqueredirect') { window.inPlace.reload(); return null; }
      var html = response.ok && (response.headers.get('content-type') || '').indexOf('text/html') === 0;
      return html ? response.text() : null;
    }).then(function (html) {
      // Replaced meanwhile by something the customer did here: that is the newer one.
      if (!html || main.firstElementChild !== asked) return;
      var next = new DOMParser().parseFromString(html, 'text/html');
      var fresh = next.getElementById('main');
      var live = main.querySelector('[data-live]');
      if (!fresh) return;
      if (next.body.getAttribute('data-who') !== who) {
        if (live) window.inPlace.reload(); else identity(next);
        return;
      }
      if (!live || live.getAttribute('data-live') === 'who' || busy()) return;
      if (fresh.getAttribute('data-stamp') !== main.getAttribute('data-stamp')
        && !window.inPlace.swap(html, null, null, true)) window.inPlace.reload();
    }).catch(function () {})  // offline for a moment: the next return asks again
      .then(function () {
        asking = false;
        if (again) { again = false; check(); }
      });
  }

  // Something changed in another tab. A page that shows nothing of the customer's own only has to
  // know whether they are still the same customer.
  function news() {
    var now = read();
    if (now === seen) return false;
    seen = now;
    var live = main.querySelector('[data-live]');
    if (now.split(' ')[0] === who && (!live || live.getAttribute('data-live') === 'who')) return false;
    check();
    return true;
  }
  function back() {
    if (document.visibilityState !== 'visible' || news()) return;
    if (main.querySelector('[data-live=""]') && Date.now() - last > 2000) check();
  }

  // Every form counts, so a new one needs nothing here. It is told once its answer shows, in place
  // or as the next page: by then this tab has read the notice that was written for it.
  function sent() { store(function () { sessionStorage.setItem(SENT, '1'); }); }
  function tell() {
    store(function () {
      if (!sessionStorage.getItem(SENT)) return;
      sessionStorage.removeItem(SENT);
      seen = who + ' ' + Date.now();
      localStorage.setItem(NEWS, seen);
    });
  }

  tell();
  document.addEventListener('submit', function (event) {
    if ((event.target.getAttribute('method') || '').toLowerCase() === 'post') sent();
  }, true);
  document.addEventListener('code:accepted', sent);
  document.addEventListener('content:replaced', function (event) { if (!event.detail || !event.detail.quiet) tell(); });
  // Refused here perhaps because another tab used it: the page then shows what came of it.
  document.addEventListener('code:refused', check);
  window.addEventListener('storage', function (event) { if (event.key === NEWS) news(); });
  document.addEventListener('visibilitychange', back);
  window.addEventListener('focus', back);
  window.addEventListener('pageshow', function (event) { if (event.persisted) check(); });
})();
