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
    // The point and a minus stay: dropped, «150000.00» read as a hundred times the
    // amount and «-10» as ten, where the server refuses both.
    amount: /[^0-9.\-]/g,
    // A panel number or price: the same, ungrouped, for a field that reads plain digits.
    number: /[^0-9.\-]/g,
    // A price with cents: a comma or a space stays too, for the server to refuse. Dropped, 19,99 read as 1999.
    decimal: /[^0-9.,\s\-]/g,
    phone: /[^0-9+]/g,
    date: /[^0-9\/]/g,
    time: /[^0-9:]/g,
    email: /[^\x20-\x7E]/g,
    username: /[^\x20-\x7E]/g,
    code: /[^A-Za-z0-9]/g
  };
  var LATIN = {email: true, username: true, code: true};
  // Allocated Iranian mobile prefixes (0900-0905, 091x, 0920-0923, 093x, 0941, 0990-0996, 0998-0999);
  // keep in sync with apps/accounts/validators.py.
  var MOBILE_SHAPE = /^(?:\+98|0098|98)?0?(9\d{9})$/;
  var MOBILE = /^(?:\+98|0098|98)?0?(9(?:0[0-5]|[13]\d|2[0-3]|41|9[0-689])\d{7})$/;
  var NAT_PREFIX = '9(?:0(?:[0-5]\\d{0,7})?|[13]\\d{0,8}|2(?:[0-3]\\d{0,7})?|4(?:1\\d{0,7})?|9(?:[0-689]\\d{0,7})?)?';
  var CC_TAIL = '(?:0(?:' + NAT_PREFIX + ')?|' + NAT_PREFIX + ')?';
  var MOBILE_PREFIX = new RegExp(
    '^(?:\\+(?:9(?:8' + CC_TAIL + ')?)?'
    + '|0(?:' + NAT_PREFIX + '|0(?:9(?:8' + CC_TAIL + ')?)?)?'
    + '|98' + CC_TAIL
    + '|' + NAT_PREFIX + ')?$'
  );
  var SHAPE_PREFIX = /^(?:\+(?:9(?:8(?:0(?:9\d{0,9})?|9\d{0,9})?)?)?|0(?:9\d{0,9}|0(?:9(?:8(?:0(?:9\d{0,9})?|9\d{0,9})?)?)?)?|9(?:8(?:09\d{0,9}|9\d{0,9})|\d{0,9}))?$/;
  var PHONE_SEPARATORS = /[\s()\-\p{Cf}]/gu;
  // The shop is Persian; only the panel's language switch makes a page English.
  var english = /^en\b/i.test(document.documentElement.lang || '');
  var KEYBOARD_HINT = english ? 'Switch your keyboard to English.' : 'کیبورد را انگلیسی کنید.';
  var PHONE_HINT = english
    ? 'A mobile number has 11 digits and starts with 09.'
    : 'شماره‌ی موبایل باید ۱۱ رقم باشد و با ۰۹ شروع شود.';
  var PHONE_PREFIX_HINT = english
    ? 'This mobile prefix does not exist.'
    : 'پیش‌شماره‌ی موبایل درست نیست.';
  var ERROR_CUE = english ? 'Error' : 'خطا';
  var WARNING_CUE = english ? 'Warning' : 'هشدار';
  var lastPhone = new WeakMap();

  function latinDigits(s) {
    return s.replace(/[۰-۹٠-٩]/g, function (d) {
      var i = FA.indexOf(d);
      return String(i < 0 ? AR.indexOf(d) : i);
    });
  }

  function normalizePhone(s) {
    var compact = latinDigits(s).replace(PHONE_SEPARATORS, '');
    return MOBILE.test(compact) ? compact.replace(MOBILE, '0$1') : s;
  }

  function trimPhone(s) {
    while (s && !MOBILE_PREFIX.test(s)) s = s.slice(0, -1);
    return s;
  }

  function clean(kind, s) {
    s = latinDigits(s);
    if (kind === 'date') s = s.replace(/[-.]/g, '/');
    if (kind === 'amount' || kind === 'number') s = s.replace(/٫/g, '.');
    if (kind === 'decimal') s = s.replace(/[٫\/]/g, '.').replace(/[٬،]/g, ',');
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

  function setInvalid(field, invalid) {
    if (invalid) {
      if (!field.hasAttribute('aria-invalid')) {
        field.setAttribute('aria-invalid', 'true');
        field.setAttribute('data-format-invalid', '');
      }
    } else if (field.hasAttribute('data-format-invalid')) {
      field.removeAttribute('aria-invalid');
      field.removeAttribute('data-format-invalid');
    }
  }

  function makeIcon(id) {
    if (!document.getElementById(id)) return null;
    var ns = 'http://www.w3.org/2000/svg';
    var svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('class', 'field__format-hint__icon');
    svg.setAttribute('aria-hidden', 'true');
    // The icons are outlines. Presentation attributes draw them the same on the shop and on the
    // panel, where no stylesheet of the page carries the stroke rules.
    [['width', '16'], ['height', '16'], ['fill', 'none'], ['stroke', 'currentColor'],
     ['stroke-width', '1.8'], ['stroke-linecap', 'round'], ['stroke-linejoin', 'round']
    ].forEach(function (pair) { svg.setAttribute(pair[0], pair[1]); });
    var use = document.createElementNS(ns, 'use');
    use.setAttribute('href', '#' + id);
    svg.appendChild(use);
    return svg;
  }

  function hint(field, show, text, tone) {
    var kind = tone || 'warning';
    var note = field.nextElementSibling;
    if (!(note && note.hasAttribute('data-keyboard-hint'))) {
      if (!show) {
        setInvalid(field, false);
        return;
      }
      note = document.createElement('p');
      note.className = 'field__format-hint';
      var icon = makeIcon(kind === 'error' ? 'i-alert' : 'i-attention');
      if (icon) note.appendChild(icon);
      // Colour alone does not say how serious it is: the word is visible, as in a notice.
      var cue = document.createElement('strong');
      cue.setAttribute('data-hint-cue', '');
      note.appendChild(cue);
      var body = document.createElement('span');
      body.setAttribute('data-hint-body', '');
      note.appendChild(body);
      field.insertAdjacentElement('afterend', note);
    }
    note.setAttribute('data-keyboard-hint', kind);
    note.setAttribute('role', kind === 'error' ? 'alert' : 'status');
    note.querySelector('[data-hint-cue]').textContent = kind === 'error' ? ERROR_CUE : WARNING_CUE;
    if (text) {
      var target = note.querySelector('[data-hint-body]') || note;
      target.textContent = text;
    }
    note.hidden = !show;
    setInvalid(field, show && kind === 'error');
  }

  function caretOf(field) {
    try { return field.selectionStart; } catch (e) { return null; }
  }

  function selectionEndOf(field) {
    try { return field.selectionEnd; } catch (e) { return null; }
  }

  function setRange(field, start, end) {
    try { field.setSelectionRange(start, end == null ? start : end); } catch (e) { /* an email field has no caret to set */ }
  }

  document.addEventListener('beforeinput', function (event) {
    var field = event.target;
    if (field.getAttribute && field.getAttribute('data-format') === 'phone') {
      lastPhone.set(field, {value: field.value, start: caretOf(field), end: selectionEndOf(field)});
    }
  });

  document.addEventListener('input', function (event) {
    var field = event.target;
    var kind = field.getAttribute && field.getAttribute('data-format');
    if (!DROP[kind]) return;
    var typed = field.value;
    var type = event.inputType || '';
    if (kind === 'phone') {
      var prev = lastPhone.get(field);
      lastPhone.delete(field);
      if (/^delete/.test(type)) {
        if (!typed || MOBILE_PREFIX.test(latinDigits(typed))) hint(field, false);
        return;
      }
      var isTyping = (type === 'insertText' && (event.data || '').length === 1) || type === 'insertCompositionText';
      if (!isTyping) {
        var whole = normalizePhone(typed);
        var valid = MOBILE.test(whole);
        if (valid || !whole) hint(field, false);
        else if ((type === 'insertFromPaste' || type === 'insertFromDrop') && whole.trim()) {
          var compact = latinDigits(whole).replace(PHONE_SEPARATORS, '');
          hint(field, true, MOBILE_SHAPE.test(compact) ? PHONE_PREFIX_HINT : PHONE_HINT, 'error');
        }
        if (whole !== typed) field.value = whole;
        return;
      }
      var candidate = clean('phone', typed);
      if (!MOBILE_PREFIX.test(candidate)) {
        var restored = prev ? prev.value : trimPhone(candidate);
        var msg = SHAPE_PREFIX.test(candidate) ? PHONE_PREFIX_HINT : PHONE_HINT;
        hint(field, !(MOBILE.test(restored) && candidate.length > restored.length), msg, 'error');
        field.value = restored;
        if (prev && prev.start != null) setRange(field, prev.start, prev.end);
        else setRange(field, restored.length);
        return;
      }
      // A letter is dropped, never kept: the field says so instead of ignoring the key.
      var letters = latinDigits(event.data || '').replace(PHONE_SEPARATORS, '').replace(/[0-9+]/g, '');
      hint(field, letters !== '', PHONE_HINT, 'error');
    }
    if (LATIN[kind]) hint(field, /[^\x00-\x7F]/.test(latinDigits(typed)), KEYBOARD_HINT, 'warning');
    var value = clean(kind, typed);
    if (value === typed) return;
    var caret = caretOf(field);
    var before = caret == null ? '' : clean(kind, typed.slice(0, caret));
    // Only in an amount are the commas ours. Anywhere else one was typed, and counts.
    var kept = (kind === 'amount' ? before.replace(/,/g, '') : before).length;
    field.value = value;
    if (caret == null) return;
    // The caret stays after the same characters it followed, whatever was dropped or grouped.
    var at = 0;
    for (var seen = 0; at < value.length && seen < kept; at++) {
      if (kind !== 'amount' || value.charAt(at) !== ',') seen++;
    }
    setRange(field, at);
  });

  // Whether a form's number and address could be accepted as they stand: a page announces a code
  // on its way only then. The server still decides.
  window.readyToSend = function (form) {
    return Array.prototype.every.call(form.querySelectorAll('[data-format="phone"], [data-format="email"]'), function (field) {
      if (field.getAttribute('data-format') === 'phone') return MOBILE.test(normalizePhone(field.value));
      return field.value.trim() !== '' && field.validity.valid;
    });
  };

  document.addEventListener('change', function (event) {
    var field = event.target;
    if (field.getAttribute && field.getAttribute('data-format') === 'phone') {
      field.value = normalizePhone(field.value);
    }
  });

  document.addEventListener('submit', function (event) {
    var fields = event.target.querySelectorAll && event.target.querySelectorAll('[data-format="phone"]');
    if (!fields) return;
    for (var i = 0; i < fields.length; i++) hint(fields[i], false);
  });
})();
