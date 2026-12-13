document.addEventListener('DOMContentLoaded', () => {
  const i18nNode = document.getElementById('supplier-i18n');
  if (!i18nNode) return;
  const i18n = JSON.parse(i18nNode.textContent || '{}');

  const PERSIAN_DIGITS = '۰۱۲۳۴۵۶۷۸۹';
  const toLatinDigits = (value) =>
    String(value || '')
      .replace(/[۰-۹]/g, (ch) => String(ch.charCodeAt(0) - 0x06f0))
      .replace(/[٠-٩]/g, (ch) => String(ch.charCodeAt(0) - 0x0660));

  const formatPanelNumber = (bigIntValue) => {
    const grouped = bigIntValue.toString().replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    if (i18n.english) return grouped;
    return grouped.replace(/[0-9]/g, (d) => PERSIAN_DIGITS[Number(d)]);
  };

  // Exact scaled BigInt half-up multiplication matching Python Decimal(priceStr) * Decimal(rate).
  const estimateTomanBigInt = (priceStr, rateBigInt) => {
    const cleaned = String(priceStr || '').trim();
    if (!/^\d+(?:\.\d+)?$/.test(cleaned)) return null;
    const parts = cleaned.split('.');
    const wholePart = parts[0];
    const fracPart = parts[1] || '';
    const scale = 10n ** BigInt(fracPart.length);
    const scaledPrice = BigInt(wholePart + fracPart);
    const product = scaledPrice * rateBigInt;
    const half = scale / 2n;
    return (product + half) / scale;
  };

  const parseRateInput = (raw) => {
    const trimmed = toLatinDigits(raw).trim();
    if (!trimmed) return { state: 'empty', value: null };
    if (trimmed.length > 32) return { state: 'invalid', value: null };
    const valid = /^[0-9]+$/.test(trimmed) || /^[0-9]{1,3}(?:[,٬][0-9]{3})+$/.test(trimmed);
    if (!valid) return { state: 'invalid', value: null };
    const digits = trimmed.replace(/[,٬]/g, '');
    const parsed = BigInt(digits);
    const maxRate = BigInt(i18n.maxRate || 100000000);
    if (parsed < 1n || parsed > maxRate) return { state: 'invalid', value: null };
    return { state: 'valid', value: parsed };
  };

  const rateInput = document.getElementById('supplier-usdt-rate');
  const rateHint = document.querySelector('[data-rate-status]');
  const rateServerError = document.querySelector('[data-rate-server-error]');
  const defaultHint = i18n.rateHint || (rateHint ? rateHint.textContent : '');
  const estimateNodes = [...document.querySelectorAll('[data-supplier-estimate]')];

  if (rateInput) {
    const syncEstimates = () => {
      if (rateServerError) rateServerError.hidden = true;
      const parsed = parseRateInput(rateInput.value);
      if (parsed.state === 'invalid') {
        rateInput.setAttribute('aria-invalid', 'true');
        if (rateHint) rateHint.textContent = i18n.invalidRate || '';
        for (const node of estimateNodes) {
          node.textContent = i18n.invalidRate || '';
        }
        return;
      }
      rateInput.removeAttribute('aria-invalid');
      if (rateHint) rateHint.textContent = defaultHint;
      if (parsed.state === 'empty') {
        for (const node of estimateNodes) {
          node.textContent = i18n.unset || '';
        }
        return;
      }
      for (const node of estimateNodes) {
        const est = estimateTomanBigInt(node.dataset.usdPrice, parsed.value);
        if (est === null) continue;
        node.textContent = `${formatPanelNumber(est)} ${i18n.currency || ''}`.trim();
      }
    };
    rateInput.addEventListener('input', syncEstimates);
  }

  // Click-to-select always works (including LAN HTTP); clipboard button activates only when available.
  const canCopy =
    typeof navigator !== 'undefined' &&
    Boolean(navigator.clipboard) &&
    typeof navigator.clipboard.writeText === 'function';

  if (canCopy) {
    for (const button of document.querySelectorAll('[data-supplier-copy]')) {
      button.hidden = false;
      button.addEventListener('click', async () => {
        const value = button.dataset.supplierCopy || '';
        try {
          await navigator.clipboard.writeText(value);
          button.textContent = i18n.copied || '';
          window.setTimeout(() => {
            button.textContent = i18n.copyLabel || '';
          }, 1600);
        } catch {
          // Clipboard blocked at runtime; manual selection on the <code> element remains available.
        }
      });
    }
  }

  // Auto-unlock temporary refresh / drop-confirm cooldown buttons once wall-clock wait elapses.
  const waitButtons = [...document.querySelectorAll('[data-supplier-wait-btn][data-wait-seconds]')];
  const waitNote = document.querySelector('[data-supplier-wait-note]');
  if (waitButtons.length > 0) {
    const initialSeconds = Math.max(
      ...waitButtons.map((btn) => Number.parseInt(btn.dataset.waitSeconds || '0', 10) || 0),
    );
    if (initialSeconds > 0) {
      const deadline = Date.now() + initialSeconds * 1000;
      for (const btn of waitButtons) {
        btn.disabled = true;
      }
      const tick = () => {
        if (Date.now() >= deadline) {
          window.clearInterval(timer);
          for (const btn of waitButtons) {
            btn.disabled = false;
            delete btn.dataset.waitSeconds;
          }
          if (waitNote) waitNote.hidden = true;
        }
      };
      const timer = window.setInterval(tick, 250);
    }
  }

  for (const toggleBtn of document.querySelectorAll('[data-supplier-toggle-all]')) {
    toggleBtn.addEventListener('click', () => {
      const shouldOpen = toggleBtn.dataset.supplierToggleAll === 'open';
      for (const group of document.querySelectorAll('details.supplier-group')) {
        group.open = shouldOpen;
      }
    });
  }
});
