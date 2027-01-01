(() => {
  // A refusal or an applied code with details typed is answered in place, leaving a POST in
  // history: a reload would resubmit it and Back would hit ERR_CACHE_MISS. Asked by GET instead,
  // the page loses only what was typed, which the session must not hold in plain text.
  history.replaceState(history.state, '', location.href);
  const root = document.querySelector('[data-checkout-login]');
  if (!root) {
    const error = document.querySelector('[data-checkout-error]')
      || document.querySelector('.field__input[aria-invalid="true"]');
    // With nothing refused, what the last button did: a live region says nothing on a new page.
    const said = document.querySelector('.checkout-page > [role="status"]');
    if (!error && said) said.tabIndex = -1;
    (error || said)?.focus();
    return;
  }
  const phone = root.querySelector('[data-inline-phone]');
  const number = phone.elements.phone;
  const numberHint = number.getAttribute('aria-describedby') || '';
  // The refusal stands above the form, so the field names it, as on the sign-in page.
  const markNumber = (refused) => {
    number.setAttribute('aria-describedby', `${numberHint}${refused ? ' checkout-login-status' : ''}`.trim());
    if (refused) number.setAttribute('aria-invalid', 'true'); else number.removeAttribute('aria-invalid');
  };
  const code = root.querySelector('[data-inline-code]');
  const resend = root.querySelector('[data-inline-resend]');
  const sms = root.querySelector('[data-inline-sms]');
  const delivery = root.querySelector('[data-code-delivery]');
  const smsDeliveryText = delivery.querySelector('#delivery-sms-text');
  const firstSmsText = smsDeliveryText.textContent;
  const status = root.querySelector('[data-login-status]');
  const said = root.querySelector('[data-code-said]');
  const edit = root.querySelector('[data-inline-edit]');
  const clock = code.querySelector('[data-code-clock]');
  const clockText = clock.querySelector('[data-code-clock-text]');
  const toFa = (value) => String(value).replace(/[0-9]/g, (d) => '۰۱۲۳۴۵۶۷۸۹'[d]);
  let resendAt = 0;
  let timer;
  let expiresAt = 0;
  let clockTimer;
  const expired = () => expiresAt > 0 && Date.now() >= expiresAt;
  // The code page's six cells, laid over this form's code field once it shows.
  let row;
  const cells = () => {
    if (!row) {
      row = window.codeCells(code, {
        onInput: () => { status.replaceChildren(); },
        onComplete: () => code.requestSubmit(),
      });
      code.querySelector('[data-code-submit]').hidden = true;
    }
    return row;
  };
  // The step the page is on. Its height follows softly, so the cart below it does not jump.
  const panel = root.querySelector('.checkout-login__body');
  const softly = () => {
    const height = panel.offsetHeight;
    // Once everything below this call has changed the step, and before it is painted.
    queueMicrotask(() => window.inPlace?.grow(panel, height));
  };
  const show = (step) => {
    phone.hidden = step !== 'phone';
    code.hidden = resend.hidden = edit.hidden = step === 'phone';
    edit.disabled = step === 'sending';
    delivery.hidden = step !== 'code';
    if (step !== 'code') sms.hidden = true;
  };
  edit.addEventListener('click', () => {
    softly();
    show('phone');
    code.reset();
    if (row) row.clear();
    clearInterval(clockTimer);
    clock.classList.add('code-blank');
    status.replaceChildren();
    phone.querySelector('input[name=phone]').focus();
  });
  // The code's own deadline, as on the sign-in page: counted from the seconds the server
  // sent, on this machine's clock, never from an absolute server time.
  function expiry(seconds) {
    clearInterval(clockTimer);
    // No deadline in the answer: show none, rather than a code already expired.
    expiresAt = seconds > 0 ? Date.now() + seconds * 1000 : 0;
    clock.classList.toggle('code-blank', !expiresAt);
    if (!expiresAt) return;
    let warned = false;
    clock.classList.replace('badge--neutral', 'badge--time');
    const tick = () => {
      const left = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
      clock.classList.remove('code-blank');
      if (left > 0) {
        const s = left % 60;
        clockText.textContent = `${toFa(Math.floor(left / 60))}:${toFa(s < 10 ? '0' + s : s)} مانده`;
        if (left <= 60 && !warned) { warned = true; said.textContent = 'هشدار: یک دقیقه از اعتبار کد مانده است.'; }
        return;
      }
      clearInterval(clockTimer);
      clockText.textContent = 'کد منقضی شد';
      clock.classList.replace('badge--time', 'badge--neutral');
      cells().disable(true);
      said.textContent = 'هشدار: اعتبار کد تمام شد. با «ارسال دوباره‌ی کد» کد جدید بگیرید.';
      resend.querySelector('button').focus();
    };
    tick();
    clockTimer = setInterval(tick, 1000);
  }
  function cooldown(seconds) {
    resendAt = Date.now() + seconds * 1000;
    clearInterval(timer);
    const tick = () => {
      const left = Math.max(0, Math.ceil((resendAt - Date.now()) / 1000));
      const button = resend.querySelector('button');
      button.disabled = left > 0;
      button.textContent = left ? `${left.toLocaleString('fa-IR')} ثانیه تا ارسال دوباره` : 'ارسال دوباره‌ی کد';
      if (!left) clearInterval(timer);
    };
    if (seconds > 0) timer = setInterval(tick, 1000);
    tick();
  }
  const BUSY = 'در حال ارسال…';
  for (const form of [phone, code, resend, sms]) {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      if (button.disabled) return;
      softly();
      button.disabled = true;
      form.setAttribute('aria-busy', 'true');
      markNumber(false);
      said.textContent = '';
      status.replaceChildren();
      const body = new FormData(form);
      const label = button.textContent;
      // The code's step shows at once, with the line that says the code is on its way.
      const ahead = form === phone && window.inPlace && window.readyToSend(phone);
      if (ahead) {
        status.append(window.inPlace.coming(root.querySelector('[data-code-sending]'), phone));
        show('sending');
        clock.classList.add('code-blank');
        cells().clear();
        cells().disable(true);
        resend.querySelector('button').disabled = true;
      } else if (form === code) {
        said.textContent = 'در حال بررسی…';
        cells().lock();
      } else button.textContent = BUSY;
      try {
        const response = await fetch(form.action, {
          method: 'POST', body,
          headers: {'Accept': 'application/json'}, credentials: 'same-origin',
        });
        if (!response.headers.get('Content-Type')?.includes('application/json')) throw new Error();
        const data = await response.json();
        softly();
        if (!data.ok) {
          window.showNotice(status, 'error', data.error || 'صفحه‌ی ثبت سفارش آماده نشد. دوباره امتحان کنید.');
          if (form === code) cells().fail(() => { row.disable(expired()); row.focus(); });
          if (ahead) show('phone');
          markNumber(form === phone);
          if (ahead) number.focus();
          return;
        }
        // Reload after session rotation to obtain the merged cart, CSRF token and quote.
        if (form === code) {
          cells().confirm(() => window.location.assign(window.location.pathname));
          return;
        }
        if (data.next) {
          window.location.assign(window.location.pathname);
          return;
        }
        phone.elements.channel.value = data.channel;
        status.replaceChildren();
        show('code');
        smsDeliveryText.textContent = data.sms_notice || firstSmsText;
        // The number the code went to, so a typo shows before the customer waits for it.
        for (const line of delivery.querySelectorAll('[data-code-phone]')) {
          line.querySelector('[data-code-phone-value]').textContent = data.phone || '';
          line.hidden = !data.phone;
        }
        delivery.querySelector('#delivery-sms').hidden = data.channel === 'telegram';
        delivery.querySelector('#delivery-telegram').hidden = data.channel !== 'telegram';
        sms.hidden = data.channel !== 'telegram';
        // Written on every send: a resend to the same channel changes nothing on screen.
        const shown = delivery.querySelector(data.channel === 'telegram' ? '#delivery-telegram' : '#delivery-sms');
        said.textContent = shown.querySelector('.notice__label').textContent + ' '
          + shown.querySelector('[data-notice-body]').textContent;
        cooldown(data.cooldown ?? 120);
        code.reset();
        cells().clear();
        cells().disable(false);
        expiry(data.expires_in);
        cells().focus();
      } catch {
        softly();
        window.showNotice(status, 'error', 'پاسخی از سایت نرسید. دوباره تلاش کنید یا صفحه‌ی ورود را باز کنید.');
        if (form === code) cells().fail(() => { row.disable(expired()); row.focus(); });
        if (ahead) { show('phone'); number.focus(); }
      } finally {
        form.removeAttribute('aria-busy');
        if (button.textContent === BUSY) button.textContent = label;
        if (form !== resend || Date.now() >= resendAt) button.disabled = false;
      }
    });
  }
})();
