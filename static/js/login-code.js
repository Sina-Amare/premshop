// The code page: six cells over the one code field, the countdown to the
// code's expiry and the resend cooldown. See login_code_verify.html for
// what the page does without it. The number's page goes on to it in place, so it
// starts again whenever in-place.js has filled the page.
(function () {
function start(event) {
  var form = document.getElementById('code-form');
  if (!form || form.hasAttribute('data-cells')) return;
  var errorBox = document.getElementById('code-error');
  var clock = document.getElementById('code-clock');
  var clockText = clock.querySelector('[data-code-clock-text]');
  var errorText = errorBox.querySelector('[data-notice-body]');
  var status = document.getElementById('code-status');
  var submitButton = document.getElementById('code-submit');
  var resendForm = document.getElementById('resend-form');
  var resendButton = document.getElementById('resend');
  var smsDeliveryText = document.getElementById('delivery-sms-text');
  var smsForm = document.getElementById('sms-form');

  var FA = '۰۱۲۳۴۵۶۷۸۹';
  var toFa = function (n) { return String(n).replace(/\d/g, function (d) { return FA[+d]; }); };

  // --- Enhance: the shared cells over the plain field. Without JS none of this runs.
  var busy = false;
  var expired = false;
  var warned = false;
  var row = window.codeCells(form, {
    onInput: function () { showError(''); },
    onComplete: function () { submit(); }
  });
  var cells = row.cells;
  submitButton.hidden = true;               // the sixth digit submits
  row.focus();

  function showError(text) {
    errorText.textContent = text;
    errorBox.hidden = !text;
  }

  // --- Submit by fetch so the cells can answer before the page changes.
  function submit() {
    if (busy || expired) return;
    busy = true;
    row.lock();
    var body = new FormData(form);
    fetch(form.action || location.href, {
      method: 'POST', body: body, credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    }).then(function (r) {
      var isJson = (r.headers.get('content-type') || '').indexOf('application/json') === 0;
      return isJson ? r.json() : Promise.reject(new Error('non-json'));
    }).then(function (data) {
      if (data.ok) {
        row.confirm(function () { location.href = data.next; });
        return;
      }
      // The fifth wrong guess spent the code: the clock stops now, and the answer
      // shown below is the server's, not the generic expiry line.
      if (data.expires_in === 0) { expiresAt = 0; tick(); }
      fail(data.error);
    }).catch(function () {
      // Anything that is not a JSON answer — the 503 page, a network drop —
      // falls back to a plain submit so the server renders what it renders.
      form.submit();
    });
  }
  function fail(message) {
    showError(message || 'ورود با این کد انجام نشد. کد را دوباره وارد کنید.');
    row.fail(function () {
      tick();
      row.disable(expired);
      (expired ? resendButton : cells[0]).focus();
      busy = false;
    });
  }
  form.addEventListener('submit', function (e) { e.preventDefault(); submit(); });

  // --- Countdown to the server's expiry, and the resend cooldown.
  // Deadlines are set from seconds-remaining the server sent, on this machine's
  // clock. Never from an absolute server time: a customer's clock may be wrong.
  var expiresIn = parseInt(form.getAttribute('data-expires-in'), 10) || 0;
  var expiresAt = Math.floor(Date.now() / 1000) + expiresIn;
  var cooldownSeconds = parseInt(form.getAttribute('data-resend-cooldown'), 10) || 0;
  // At expiry focus moves to the resend button, which needs to be enabled.
  var cooldownUntil = Math.floor(Date.now() / 1000) + Math.min(cooldownSeconds, expiresIn);
  var resendPending = false;

  function tick() {
    var now = Math.floor(Date.now() / 1000);
    var left = expiresAt - now;
    var justExpired = false;
    if (left > 0) {
      var m = Math.floor(left / 60), s = left % 60;
      clockText.textContent = toFa(m) + ':' + toFa(s < 10 ? '0' + s : s) + ' مانده';
      clock.classList.remove('code-blank');
      if (left <= 60 && !warned) { warned = true; status.textContent = 'هشدار: یک دقیقه از اعتبار کد مانده است.'; }
      if (expired) { expired = false; row.disable(false); }
    } else if (!expired) {
      expired = true;
      justExpired = true;
      clockText.textContent = 'کد منقضی شد';
      clock.classList.remove('code-blank');
      clock.classList.replace('badge--time', 'badge--neutral');   // the clock has stopped
      row.disable(true);
      showError('');
      status.textContent = 'هشدار: اعتبار کد تمام شد. با «ارسال دوباره» کد جدید بگیرید.';
      resendButton.classList.replace('btn--ghost', 'btn--primary');
    }
    var wait = cooldownUntil - now;
    if (resendPending) {
      resendButton.disabled = true;
      resendButton.textContent = 'در حال ارسال…';
    } else if (wait > 0) {
      resendButton.disabled = true;
      resendButton.textContent = 'ارسال دوباره (' + toFa(wait) + ')';
    } else {
      resendButton.disabled = false;
      resendButton.textContent = 'ارسال دوباره';
    }
    // The cells were just disabled under the customer's cursor; focus goes to
    // the one thing left to do rather than falling to the page body.
    if (justExpired) resendButton.focus();
  }
  tick();
  var timer = setInterval(function () {
    if (form.isConnected) tick(); else clearInterval(timer);
  }, 1000);

  function say(channel) {
    var delivery = document.getElementById(channel === 'telegram' ? 'delivery-telegram' : 'delivery-sms');
    var said = channel === 'telegram' ? delivery.querySelector('[data-notice-body]') : smsDeliveryText;
    status.textContent = delivery.querySelector('.notice__label').textContent + ' ' + said.textContent;
  }

  function resendCode(e) {
    var sendForm = e.currentTarget;
    e.preventDefault();
    if (resendPending || (sendForm === resendForm && resendButton.disabled)) return;
    resendPending = true;
    smsForm.querySelector('button').disabled = true;
    tick();
    fetch(sendForm.action, {
      method: 'POST', body: new FormData(sendForm), credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    }).then(function (r) { return r.json(); }).then(function (data) {
      if (data.ok) {
        expiresAt = Math.floor(Date.now() / 1000) + (data.expires_in || 0);
        cooldownUntil = Math.floor(Date.now() / 1000) + (data.cooldown ?? 120);
        expired = false;
        warned = false;
        clock.classList.replace('badge--neutral', 'badge--time');
        resendButton.classList.replace('btn--primary', 'btn--ghost');
        showError('');
        row.clear();
        row.disable(false);
        row.focus();
        document.getElementById('delivery-sms').hidden = data.channel === 'telegram';
        document.getElementById('delivery-telegram').hidden = data.channel !== 'telegram';
        smsForm.hidden = data.channel !== 'telegram';
        if (data.sms_notice) smsDeliveryText.textContent = data.sms_notice;
        say(data.channel);
      } else {
        showError(data.error);
        // A refusal never shortens a wait the server already set: the longer one stays.
        cooldownUntil = Math.max(cooldownUntil, Math.floor(Date.now() / 1000) + 5);
      }
      resendPending = false;
      smsForm.querySelector('button').disabled = false;
      tick();
    }).catch(function () {
      showError('پاسخی از سایت نرسید. اگر کد جدیدی دریافت نکردید، دوباره امتحان کنید.');
      cooldownUntil = Math.max(cooldownUntil, Math.floor(Date.now() / 1000) + 5);
      resendPending = false;
      smsForm.querySelector('button').disabled = false;
      tick();
    });
  }
  resendForm.addEventListener('submit', resendCode);
  smsForm.addEventListener('submit', resendCode);
  // Gone on to in place: no new page is read out, so what it says of the code is.
  if (event) setTimeout(function () { say(smsForm.hidden ? 'sms' : 'telegram'); }, 300);
}
start();
document.addEventListener('content:replaced', start);
})();
