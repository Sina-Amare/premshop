// The order page is one page in sections: what was delivered, the replacement requests, what
// happened and what was bought. One is open at a time and the address names it, so a link in a
// message, a reload and another tab all land on the right one. The server marks the one to begin
// with (data-open) and prints every section, so without this script all are read in turn.
(function () {
  'use strict';
  // Looked up each time: a form's answer replaces the page's content (in-place.js).
  function panels() { return document.querySelector('.order-panels'); }

  function named(hash) {
    var id = hash && hash.charAt(0) === '#' ? hash.slice(1) : hash;
    try { return id ? document.getElementById(decodeURIComponent(id)) : null; } catch (e) { return null; }
  }

  // Opens the section that holds `target`, and the folds around it. False when it is in none.
  function open(target) {
    var box = panels();
    if (!box) return false;
    for (var fold = target; fold && fold !== box; fold = fold.parentElement) {
      if (fold.tagName === 'DETAILS') fold.open = true;
    }
    var panel = target && target.closest('.order-panel');
    if (panel && box.contains(panel)) {
      box.querySelectorAll('.order-panel').forEach(function (one) { one.toggleAttribute('data-open', one === panel); });
    }
    mark();
    return !!panel;
  }

  // The first thing in a section is shown with the section's own title over it.
  function show(target) {
    var panel = target.closest('.order-panel');
    var near = panel && target.getBoundingClientRect().top - panel.getBoundingClientRect().top < 160;
    (near ? panel : target).scrollIntoView({ block: 'start' });
  }

  // The links above say which section is open.
  function mark() {
    var box = panels();
    if (!box) return;
    box.setAttribute('data-ready', '');
    var shown = box.querySelector('.order-panel[data-open]');
    document.querySelectorAll('.order-nav a').forEach(function (link) {
      if (shown && link.hash === '#' + shown.id) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    });
  }

  function go(hash, tab) {
    var target = named(hash);
    if (!target || !target.closest('#main')) return false;
    open(target);
    history.replaceState(history.state, '', hash);
    if (tab) return true;  // the links stay under the finger; only what is below them changes
    show(target);
    if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
    target.focus({ preventScroll: true });
    return true;
  }

  document.addEventListener('click', function (event) {
    var link = event.target.closest && event.target.closest('#main a[href^="#"]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (go(link.hash, !!link.closest('.order-nav'))) event.preventDefault();
  });
  window.addEventListener('hashchange', function () {
    var target = named(location.hash);
    if (target && open(target)) show(target);
  });

  // For a script that replaced the page's content or read a code from the address.
  window.openSection = function (id) { open(named(id)); };

  var target = named(location.hash);
  open(target);
  // The browser scrolled before the section was open, or to a fold that was still shut.
  if (target && target.closest('.order-panel')) show(target);
})();
