// A code that changes its own card, named in data-code-card: an order's delivery or the
// account's email. The shared six cells lie over the code field. The sixth digit sends it;
// the row turns green and the card is brought up to date in place, or it turns red and clears.
// Without this script the plain field and its button post as before.
(function () {
  // The code email's button opens this page with '#code=<digits>': read once as the page loads and
  // wiped from the address, so it stays out of history and never fills a form asked for later.
  var handed = /^#code=(\d{6})$/.exec(location.hash);
  if (handed) history.replaceState(null, '', location.pathname + location.search);
  function start() {
    var form = document.querySelector('form[data-code-card]');
    if (!form || !window.codeCells || form.hasAttribute('data-cells-ready')) return;
    form.setAttribute('data-cells-ready', '');
    var card = form.getAttribute('data-code-card');
    var errorBox = form.querySelector('.field__error');
    var busy = false;
    var row = window.codeCells(form, {
      onInput: function () { show(''); },
      onComplete: function () { submit(); }
    });
    form.querySelector('[type="submit"]').hidden = true;

    function show(text) {
      errorBox.textContent = text;
      errorBox.hidden = !text;
    }
    function submit() {
      if (busy) return;
      busy = true;
      row.lock();
      fetch(form.action, {
        method: 'POST', body: new FormData(form), credentials: 'same-origin', redirect: 'manual',
        headers: { 'Accept': 'application/json' }
      }).then(function (r) {
        var isJson = (r.headers.get('content-type') || '').indexOf('application/json') === 0;
        return isJson ? r.json() : Promise.reject(new Error('non-json'));
      }).then(function (data) {
        if (data.ok) {
          row.confirm(function () {
            var samePage = new URL(data.next, location.href).pathname === location.pathname;
            if (samePage && window.inPlace) {
              window.inPlace.refresh(data.next, card);
              return;
            }
            // The address differs only by its fragment, which would not reload.
            location.replace(data.next);
            if (samePage) location.reload();
          });
          return;
        }
        show(data.error);
        row.fail(function () { row.disable(false); row.focus(); busy = false; });
      }).catch(function () {
        // A 503 page or a dropped connection, perhaps after the server used the code: the page
        // asks what the server now holds and never posts the code again.
        if (window.inPlace) window.inPlace.refresh(location.href, card);
        else location.replace(location.pathname + location.search);
      });
    }
    form.addEventListener('submit', function (e) { e.preventDefault(); submit(); });
    // Filled in, which sends it.
    if (handed) {
      history.replaceState(null, '', location.pathname + location.search + '#' + card);
      row.fill(handed[1]);
    }
  }
  start();
  handed = null;
  document.addEventListener('content:replaced', start);
})();
