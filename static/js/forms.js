// A form on its way looks busy, every one of them: the button that was pressed shows a small
// ring and takes no second press. data-busy gives it a line of its own for a longer wait. One
// listener on the document also covers a form that in-place.js has just put on the page.
(function () {
  function free(form) {
    Array.prototype.forEach.call(form.elements, function (button) {
      if (!button.classList.contains('is-busy')) return;
      button.classList.remove('is-busy');
      button.disabled = false;
      if (button.hasAttribute('data-label')) {
        button.textContent = button.getAttribute('data-label');
        button.removeAttribute('data-label');
      }
    });
  }
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if ((form.getAttribute('method') || '').toLowerCase() !== 'post') return;
    var button = event.submitter || form.querySelector('button[type="submit"]');
    if (!button || button.tagName !== 'BUTTON') return;
    // Once the browser has taken what it sends: a button disabled earlier leaves its value out.
    setTimeout(function () {
      // A script that sends the form itself shows its own progress; in-place.js leaves it to this.
      if (event.defaultPrevented && !form.hasAttribute('data-sending')) return;
      button.classList.add('is-busy');
      button.disabled = true;
      // A load the customer stopped says nothing; in-place.js frees its own forms.
      if (!event.defaultPrevented) setTimeout(function () { free(form); }, 20000);
      if (!button.hasAttribute('data-busy')) return;
      button.setAttribute('data-label', button.textContent);
      button.textContent = button.getAttribute('data-busy');
    });
  });
  // Back to a page the browser had kept: nothing is on its way any more.
  window.addEventListener('pageshow', function (event) {
    if (event.persisted) Array.prototype.forEach.call(document.forms, free);
  });
  window.freeForm = free;
})();
