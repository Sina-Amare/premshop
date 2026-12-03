// A field marked data-format keeps only what it can hold, as it is typed: Persian
// and Arabic digits become Latin ones, anything else the field can never take is
// dropped, and a letter typed on a Persian keyboard where Latin is needed shows a
// hint. An email or a username loses only what is not Latin and its outer spaces:
// dropping a space or a colon from a paste («Sina <sina@…>», a t.me link) would glue
// it into another valid address, so the paste stays for the server to refuse.
// The server checks everything again; this spares the customer a refused form.
// One listener on the document also covers a form that in-place.js has just put
// on the page. Storefront and panel share it.
(function () {
  var FA = '۰۱۲۳۴۵۶۷۸۹', AR = '٠١٢٣٤٥٦٧٨٩';
  var DROP = {
    digits: /[^0-9]/g,
    // The point stays: dropped, «150000.00» read as a hundred times the amount.
    amount: /[^0-9.]/g,
    phone: /[^0-9+]/g,
    date: /[^0-9\/]/g,
    time: /[^0-9:]/g,
    email: /[^\x20-\x7E]/g,
    username: /[^\x20-\x7E]/g,
    code: /[^A-Za-z0-9]/g
  };
  var LATIN = {email: true, username: true, code: true};
  // The rule normalize_mobile_phone applies on the server.
  var MOBILE = /^(?:\+98|0098|98)?0?(9\d{9})$/;

  function latinDigits(s) {
    return s.replace(/[۰-۹٠-٩]/g, function (d) {
      var i = FA.indexOf(d);
      return String(i < 0 ? AR.indexOf(d) : i);
    });
  }

  function clean(kind, s) {
    s = latinDigits(s);
    if (kind === 'date') s = s.replace(/[-.]/g, '/');
    if (kind === 'amount') s = s.replace(/٫/g, '.');
    s = s.replace(DROP[kind], '');
    if (kind === 'email' || kind === 'username') s = s.trim();
    if (kind === 'phone') s = s.charAt(0) + s.slice(1).replace(/\+/g, '');
    if (kind === 'code') s = s.toUpperCase();
    // Only whole tomans are grouped; a decimal part stays, for the server to refuse.
    if (kind === 'amount') {
      s = s.replace(/^\d+/, function (whole) { return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ','); });
    }
    return s;
  }

  function hint(field, show) {
    var note = field.nextElementSibling;
    if (!(note && note.hasAttribute('data-keyboard-hint'))) {
      if (!show) return;
      note = document.createElement('p');
      note.className = 'small';
      note.setAttribute('data-keyboard-hint', '');
      note.setAttribute('role', 'status');
      note.textContent = 'کیبورد را انگلیسی کنید.';
      field.insertAdjacentElement('afterend', note);
    }
    note.hidden = !show;
  }

  function caretOf(field) {
    try { return field.selectionStart; } catch (e) { return null; }
  }

  document.addEventListener('input', function (event) {
    var field = event.target;
    var kind = field.getAttribute && field.getAttribute('data-format');
    if (!DROP[kind]) return;
    var typed = field.value;
    if (LATIN[kind]) hint(field, /[^\x00-\x7F]/.test(latinDigits(typed)));
    var value = clean(kind, typed);
    // A paste or an autofill arrives whole, so a number in any spelling is set right at once;
    // while it is typed, "98…" could still be the start of +98.
    if (kind === 'phone' && !/^(insertText|delete)/.test(event.inputType || '')) {
      value = value.replace(MOBILE, '0$1');
    }
    if (value === typed) return;
    var caret = caretOf(field);
    var kept = caret == null ? 0 : clean(kind, typed.slice(0, caret)).replace(/,/g, '').length;
    field.value = value;
    if (caret == null) return;
    // The caret stays after the same characters it followed, whatever was dropped or grouped.
    var at = 0;
    for (var seen = 0; at < value.length && seen < kept; at++) {
      if (value.charAt(at) !== ',') seen++;
    }
    try { field.setSelectionRange(at, at); } catch (e) { /* an email field has no caret to set */ }
  });

  document.addEventListener('change', function (event) {
    var field = event.target;
    if (field.getAttribute && field.getAttribute('data-format') === 'phone') {
      field.value = field.value.replace(MOBILE, '0$1');
    }
  });
})();
