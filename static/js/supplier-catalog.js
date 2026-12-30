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

  const foldForMatch = (value) =>
    String(value || '')
      .normalize('NFC')
      .toLowerCase()
      .replace(/[\u00df\u1e9e]/g, 'ss')
      .replace(/\u03c2/g, '\u03c3');

  const compareCodePoints = (a, b) => {
    const iterA = a[Symbol.iterator]();
    const iterB = b[Symbol.iterator]();
    while (true) {
      const nextA = iterA.next();
      const nextB = iterB.next();
      if (nextA.done && nextB.done) return 0;
      if (nextA.done) return -1;
      if (nextB.done) return 1;
      const cpA = nextA.value.codePointAt(0);
      const cpB = nextB.value.codePointAt(0);
      if (cpA !== cpB) return cpA - cpB;
    }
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
  const defaultHint = rateHint ? rateHint.textContent : '';

  if (rateInput) {
    // Profit and loss follow the rate being typed, so they never argue with the estimate above.
    const syncMargins = (rate) => {
      for (const node of document.querySelectorAll('[data-supplier-margin]')) {
        const cost = rate === null ? null : estimateTomanBigInt(node.dataset.usdPrice, rate);
        node.hidden = cost === null;
        const raised = node.parentElement.querySelector('[data-supplier-raised]');
        if (cost === null) {
          if (raised) raised.hidden = true;
          continue;
        }
        let price = BigInt(node.dataset.planPrice || '0');
        const { minProfit } = node.dataset;
        // The shop raises the price to the next whole thousand that leaves this much.
        if (minProfit && cost + BigInt(minProfit) > price) price = ((cost + BigInt(minProfit) + 999n) / 1000n) * 1000n;
        // Beside the profit: the price the site would have to go up to for it.
        if (raised) {
          raised.hidden = price <= BigInt(raised.dataset.sitePrice);
          raised.firstElementChild.textContent = `${formatPanelNumber(price)} ${i18n.currency || ''}`.trim();
        }
        const margin = price - cost;
        const isLoss = margin < 0n;
        node.dataset.tone = isLoss ? 'problem' : 'done';
        node.textContent =
          `${isLoss ? i18n.loss : i18n.profit} ${formatPanelNumber(isLoss ? -margin : margin)} ${i18n.currency || ''}`.trim();
      }
    };
    const syncEstimates = () => {
      if (rateServerError) rateServerError.hidden = true;
      const estimateNodes = document.querySelectorAll('[data-supplier-estimate]');
      const parsed = parseRateInput(rateInput.value);
      syncMargins(parsed.state === 'valid' ? parsed.value : null);
      const invalid = parsed.state === 'invalid';
      if (invalid) rateInput.setAttribute('aria-invalid', 'true');
      else rateInput.removeAttribute('aria-invalid');
      if (rateHint) {
        rateHint.textContent = invalid ? i18n.invalidRate || '' : defaultHint;
        rateHint.dataset.tone = invalid ? 'problem' : '';
      }
      // The field says what is wrong with the rate once; fifty rows need not repeat it.
      for (const node of estimateNodes) {
        const est =
          parsed.state === 'valid'
            ? estimateTomanBigInt(node.dataset.usdPrice, parsed.value)
            : null;
        node.hidden = est === null;
        if (est === null) continue;
        node.textContent = `${formatPanelNumber(est)} ${i18n.currency || ''}`.trim();
      }
    };
    let rateTyped = false;
    rateInput.addEventListener('input', () => {
      rateTyped = true;
      syncEstimates();
    });
    // Rows swapped in while a new rate is being tried show that rate too.
    document.addEventListener('supply:swap', () => {
      if (rateTyped) syncEstimates();
    });
  }

  // A new discount price typed under «نگه داشتن تخفیف فعلی» means the other choice.
  document.getElementById('approve-promo')?.addEventListener('input', (event) => {
    const change = event.target.form.querySelector('[name="promo_action"][value="update"]');
    if (change) change.checked = true;
  });
  // And choosing to keep the discount takes the typed price back, or the save would ask which of
  // the two was meant.
  document.querySelector('[name="promo_action"][value="keep"]')?.addEventListener('change', (event) => {
    const { new_promo_price: price, promo_shown: shown } = event.target.form.elements;
    if (price && shown) price.value = shown.value;
  });

  // The rate opens over the list on a wide screen, so it goes away the ways a menu does.
  // A rate that was typed and not saved is never thrown away by a press beside the box.
  const rateBox = document.querySelector('details[data-supply-rate]');
  if (rateBox && rateInput) {
    const floats = window.matchMedia('(min-width: 768px)');
    const rates = [...rateBox.querySelectorAll('input[type="text"]')];
    const closeIfUntouched = () => {
      const untouched = rates.every(
        (input) => input.value === input.defaultValue && !input.hasAttribute('aria-invalid'),
      );
      if (rateBox.open && floats.matches && untouched) rateBox.open = false;
    };
    rateBox.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || !rateBox.open) return;
      event.preventDefault();
      for (const input of rates) {
        if (input.value === input.defaultValue) continue;
        input.value = input.defaultValue;
        input.dispatchEvent(new Event('input', { bubbles: true }));
      }
      rateBox.open = false;
      rateBox.querySelector('summary').focus();
    });
    document.addEventListener('pointerdown', (event) => {
      if (!rateBox.contains(event.target)) closeIfUntouched();
    });
    rateBox.addEventListener('focusout', (event) => {
      if (event.relatedTarget && !rateBox.contains(event.relatedTarget)) closeIfUntouched();
    });
  }

  // Filters that apply as soon as one is chosen; the button is for a typed word and for a
  // page without this script. The box that finds a supplier in the list filters nothing.
  const FILTER_IN_USE = 'supply-filter-in-use';
  for (const form of document.querySelectorAll('form[data-apply-on-change]')) {
    // An arrow key changes a list one choice at a time, so it applies when the list is left.
    let stepping = null;
    form.addEventListener('keydown', (event) => {
      if (event.target.tagName === 'SELECT' && event.key !== 'Tab') stepping = event.target;
    });
    form.addEventListener('pointerdown', () => {
      stepping = null;
    });
    let waiting = false;
    form.addEventListener('change', (event) => {
      if (event.target.type === 'search' || event.target.closest('[data-supplier-picker]')) return;
      if (event.target === stepping) waiting = true;
      else form.requestSubmit();
    });
    form.addEventListener('focusout', () => {
      // By then the next field has the focus, and the page that follows gives it back.
      if (waiting) window.setTimeout(() => form.requestSubmit(), 0);
      waiting = false;
    });
    const inUse = window.sessionStorage.getItem(FILTER_IN_USE);
    window.sessionStorage.removeItem(FILTER_IN_USE);
    if (inUse) form.querySelector(`[name="${CSS.escape(inUse)}"]`)?.focus({ preventScroll: true });
    // Several suppliers are ticked one after another, so they apply when their list closes.
    const picker = form.querySelector('[data-supplier-picker]');
    let picked = false;
    picker?.addEventListener('change', (event) => {
      if (event.target.type !== 'search') picked = true;
    });
    picker?.addEventListener('toggle', () => {
      if (!picker.open && picked) form.requestSubmit();
    });
    form.addEventListener('submit', () => {
      const field = document.activeElement;
      if (form.contains(field) && field.name) {
        window.sessionStorage.setItem(FILTER_IN_USE, field.name);
      }
      // An address says only what was chosen.
      for (const field of form.elements) {
        const isUnset = field.tagName === 'SELECT' ? field.value === 'all' : field.value === '';
        if (field.name && isUnset) field.disabled = true;
      }
    });
    // Coming back to this page finds it as it was left, with those fields still off.
    window.addEventListener('pageshow', () => {
      for (const field of form.elements) field.disabled = false;
    });
  }

  // Anything a reload would take from the operator: an open offer, an action on its way, the
  // rate's box, a field with something typed in it.
  const workInProgress = (scope) => {
    if (scope.querySelector('[data-offer][data-open], [data-offer][aria-busy="true"]')) return true;
    if (scope.querySelector('details[data-supply-rate][open]')) return true;
    return [...scope.querySelectorAll('input, textarea, select')].some((field) => {
      if (field === document.activeElement) return true;
      if (field.closest('[data-offer-filters], [data-dir-form]') || field.type === 'hidden') {
        return false;
      }
      // The panel's file box hides the browser's own control, so it is asked before the check below.
      if (field.type === 'file') return field.files.length > 0;
      if (!field.getClientRects().length) return false;
      if (field.type === 'checkbox') return field.checked !== field.defaultChecked;
      if (field.tagName === 'SELECT') {
        const first = [...field.options].find((option) => option.defaultSelected);
        return field.value !== (first || field.options[0])?.value;
      }
      return field.value !== field.defaultValue;
    });
  };

  // How far a refresh of many suppliers is, in words and on the bar beside them. Until one list
  // is being read, and while the program is off, the words are how many lists wait.
  const showBatchProgress = (batch, banner, isOff = false) => {
    if (!banner || !i18n.batchProgressPattern) return;
    const done = Number(batch.done || 0);
    const total = Number(batch.total || 0);
    const waits = isOff || (done === 0 && Number(batch.running || 0) === 0);
    const values = { count: total - done, done, total };
    banner.hidden = false;
    banner.dataset.tone = 'progress';
    banner.textContent = (waits ? i18n.batchWaitingPattern : i18n.batchProgressPattern).replace(
      /%\((\w+)\)s/g,
      (_match, name) => formatPanelNumber(BigInt(values[name])),
    );
    const bar = document.querySelector('[data-supplier-progress]');
    if (bar) {
      bar.max = total || 1;
      bar.value = done;
    }
  };

  // The program that carries the refreshes out may be off. The page's notice says so, and goes
  // by itself once the program is back; until then only the lists that wait are counted.
  const OFF_INTERVAL_MS = 10000;
  const updatesOffNotice = document.querySelector('[data-updates-off]');
  const showUpdatesOff = (isOff, banner, batch) => {
    if (updatesOffNotice) updatesOffNotice.hidden = !isOff;
    if (!isOff || !banner) return;
    if (batch && Number(batch.queued || 0) + Number(batch.running || 0) > 0) {
      showBatchProgress(batch, banner, true);
    } else {
      banner.hidden = true;
    }
  };

  // The refresh is over. The page shows the new list by itself, unless that would take away
  // what the operator is in the middle of: then the new list is one press away. A page that is
  // opened with a finished batch says what came of it.
  const showFreshList = (scope, banner, batch) => {
    const show = () => {
      const url = new URL(window.location.href);
      if (batch) url.searchParams.set('batch', batch.id);
      else url.searchParams.delete('batch');
      if (url.href === window.location.href) window.location.reload();
      else window.location.replace(url.href);
    };
    const button = scope.querySelector('[data-supplier-show-fresh]');
    if (!button || !workInProgress(scope)) {
      show();
      return;
    }
    if (banner) {
      banner.hidden = false;
      banner.dataset.tone = (batch && batch.tone) || 'done';
      banner.textContent = (batch && batch.result) || i18n.refreshDoneMessage || '';
    }
    button.hidden = false;
    button.addEventListener('click', show, { once: true });
  };

  // The result is said once, so the batch leaves the address. Nobody pressed anything for this
  // page to load, so the result is read out too: a region that arrives with its text is silent,
  // one whose text is put in again is not.
  const opened = new URL(window.location.href);
  if (opened.searchParams.has('batch') && !document.querySelector('[data-tracked-batch]')) {
    opened.searchParams.delete('batch');
    window.history.replaceState(null, '', opened.href);
    const told = document.querySelector('[data-panel-messages]');
    if (told) {
      const region = document.createElement('div');
      region.setAttribute('role', 'status');
      told.replaceWith(region);
      region.append(told);
      window.setTimeout(() => told.replaceWith(told.cloneNode(true)), 500);
    }
  }

  // Click-to-select always works (including LAN HTTP); clipboard button activates only when available.
  const canCopy =
    typeof navigator !== 'undefined' &&
    Boolean(navigator.clipboard) &&
    typeof navigator.clipboard.writeText === 'function';

  if (canCopy) {
    const buildLiveSummary = (button) => {
      const prefix = button.dataset.copySummaryPrefix || '';
      if (!prefix) return button.dataset.supplierCopySummary || '';
      const suffix = button.dataset.copySummarySuffix || '';
      const usdPrice = button.dataset.copyUsdPrice || '';
      let pricedPrefix = prefix;
      if (usdPrice && rateInput) {
        const parsed = parseRateInput(rateInput.value);
        if (parsed.state === 'valid') {
          const est = estimateTomanBigInt(usdPrice, parsed.value);
          if (est !== null) {
            const estText = `${formatPanelNumber(est)} ${i18n.currency || ''}`.trim();
            pricedPrefix = `${prefix} (${estText})`;
          }
        }
      } else if (usdPrice && !rateInput) {
        return button.dataset.supplierCopySummary || '';
      }
      return suffix ? `${pricedPrefix} | ${suffix}` : pricedPrefix;
    };

    const wireCopyButton = (button, valueGetter, fallbackLabel) => {
      button.hidden = false;
      const originalLabel = button.textContent.trim() || fallbackLabel;
      button.addEventListener('click', async () => {
        const value = valueGetter(button);
        try {
          await navigator.clipboard.writeText(value);
          button.textContent = i18n.copied || '';
          window.setTimeout(() => {
            button.textContent = originalLabel;
          }, 1600);
        } catch {
          // Clipboard blocked at runtime; manual selection on the <code> element remains available.
        }
      });
    };
    const wireCopyButtons = (root) => {
      for (const button of root.querySelectorAll('[data-supplier-copy]')) {
        wireCopyButton(button, (el) => el.dataset.supplierCopy || '', i18n.copyLabel || '');
      }
      for (const button of root.querySelectorAll('[data-supplier-copy-summary]')) {
        wireCopyButton(button, buildLiveSummary, i18n.copySummaryLabel || '');
      }
    };
    wireCopyButtons(document);
    document.addEventListener('supply:swap', (event) => wireCopyButtons(event.detail.root));
  }

  // Auto-unlock temporary refresh / drop-confirm cooldown buttons per button once its wait elapses.
  const waitNote = document.querySelector('[data-supplier-wait-note]');
  const waitTimers = new WeakMap();
  const clearWaitMessaging = (btn, prevReason) => {
    const scope = btn.closest('[data-dir-row]');
    if (!scope) return;
    const feedback = scope.querySelector('[data-supplier-feedback]');
    if (feedback) {
      feedback.textContent = '';
      feedback.hidden = true;
    }
    const hint = scope.querySelector('[data-supplier-next-hint]');
    const errNode = scope.querySelector('[data-supplier-error-text]');
    if (prevReason === 'rate_limited') {
      if (errNode) {
        errNode.textContent = '';
        errNode.hidden = true;
      }
      if (hint) {
        if (i18n.retryReadyHint) {
          hint.textContent = i18n.retryReadyHint;
          hint.hidden = false;
        } else {
          hint.textContent = '';
          hint.hidden = true;
        }
      }
    } else if (hint) {
      hint.textContent = '';
      hint.hidden = true;
    }
  };
  const armWaitButton = (btn, seconds, { reason = '' } = {}) => {
    const secs = Number.parseInt(String(seconds || '0'), 10) || 0;
    const prev = waitTimers.get(btn);
    if (prev) window.clearInterval(prev);
    if (secs <= 0) {
      btn.disabled = false;
      delete btn.dataset.waitSeconds;
      delete btn.dataset.waitReason;
      return;
    }
    const effectiveReason = reason || btn.dataset.waitReason || '';
    btn.disabled = true;
    btn.dataset.waitSeconds = String(secs);
    if (effectiveReason) btn.dataset.waitReason = effectiveReason;
    const deadline = Date.now() + secs * 1000;
    const timer = window.setInterval(() => {
      if (Date.now() >= deadline) {
        window.clearInterval(timer);
        waitTimers.delete(btn);
        const expiredReason = btn.dataset.waitReason || effectiveReason;
        btn.disabled = false;
        delete btn.dataset.waitSeconds;
        delete btn.dataset.waitReason;
        clearWaitMessaging(btn, expiredReason);
        if (waitNote && !document.querySelector('[data-supplier-wait-btn][data-wait-seconds]')) {
          waitNote.hidden = true;
        }
      }
    }, 250);
    waitTimers.set(btn, timer);
  };
  for (const btn of document.querySelectorAll('[data-supplier-wait-btn][data-wait-seconds]')) {
    armWaitButton(btn, btn.dataset.waitSeconds, { reason: btn.dataset.waitReason || '' });
  }

  // Bounded-cadence polling on non-directory pages (Offers / Supplier detail) while jobs run.
  const pollingRoot = document.querySelector(
    '[data-supplier-active-jobs][data-status-url]:not([data-supplier-directory])',
  );
  if (pollingRoot) {
    const statusUrl = pollingRoot.dataset.statusUrl;
    const trackedBatch = pollingRoot.dataset.trackedBatch || '';
    const trackedSupplier = pollingRoot.dataset.supplierKey || '';
    const jobBanner = document.querySelector('[data-supplier-job-banner]');
    const retryBtn = document.querySelector('[data-supplier-poll-retry]');
    const BASE_INTERVAL_MS = 2500;
    const MAX_INTERVAL_MS = 5000;
    const REQUEST_TIMEOUT_MS = 10000;
    const ERROR_BACKOFF_MS = [5000, 10000];

    let pollTimer = null;
    let activeController = null;
    let stopped = false;
    let inFlight = false;
    // A page that only waits for the program to come back has no list to bring up to date.
    let awaitsList = pollingRoot.dataset.supplierActiveJobs === 'true';
    let errors = 0;
    let unchangedPolls = 0;
    let lastProgressKey = '';
    let lastBannerText = jobBanner ? jobBanner.textContent.trim() : '';
    let bannerWasHidden = false;

    const scheduleNext = (delayMs) => {
      if (stopped) return;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      pollTimer = window.setTimeout(pollOnce, delayMs);
    };

    const finishTracking = (batch) => {
      stopped = true;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      if (activeController) {
        activeController.abort();
        activeController = null;
      }
      showFreshList(pollingRoot, jobBanner, batch);
    };

    const handlePollError = () => {
      errors += 1;
      if (errors >= 3) {
        if (pollTimer !== null) window.clearTimeout(pollTimer);
        pollTimer = null;
        if (jobBanner) {
          // Hidden while nothing runs, but the button beside it needs its reason.
          bannerWasHidden = jobBanner.hidden;
          jobBanner.hidden = false;
          jobBanner.dataset.tone = 'attention';
          if (i18n.pollErrorText) jobBanner.textContent = i18n.pollErrorText;
        }
        if (retryBtn) retryBtn.hidden = false;
        return;
      }
      const backoff = ERROR_BACKOFF_MS[Math.min(errors - 1, ERROR_BACKOFF_MS.length - 1)];
      scheduleNext(backoff);
    };

    const fetchStatusWithTimeout = () => {
      const controller = typeof AbortController === 'function' ? new AbortController() : null;
      activeController = controller;
      const opts = {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      };
      if (controller) opts.signal = controller.signal;
      return new Promise((resolve, reject) => {
        const timerId = window.setTimeout(() => {
          if (controller) controller.abort();
          reject(new Error('poll_timeout'));
        }, REQUEST_TIMEOUT_MS);
        fetch(statusUrl, opts)
          .then((resp) => {
            if (!resp.ok) {
              throw new Error('poll_http_error');
            }
            return resp.json();
          })
          .then((data) => {
            window.clearTimeout(timerId);
            resolve(data);
          })
          .catch((err) => {
            window.clearTimeout(timerId);
            reject(err);
          });
      }).finally(() => {
        if (activeController === controller) activeController = null;
      });
    };

    const updateBatchBanner = (batch) => {
      if (!jobBanner || !batch) return;
      showBatchProgress(batch, jobBanner);
      lastBannerText = jobBanner.textContent;
    };

    const pollOnce = async () => {
      if (stopped || inFlight) return;
      inFlight = true;
      try {
        const data = await fetchStatusWithTimeout();
        if (stopped) {
          inFlight = false;
          return;
        }
        errors = 0;
        if (retryBtn) retryBtn.hidden = true;
        const isOff = Boolean(data && data.updates_off);
        showUpdatesOff(isOff, jobBanner, trackedSupplier ? null : data && data.batch);
        const list = data && Array.isArray(data.suppliers) ? data.suppliers : [];
        const own = list.find((entry) => entry && entry.key === trackedSupplier);
        const ownStatus = own && own.job ? own.job.status : '';
        // A supplier's own page waits for that supplier alone.
        const isWaiting = trackedSupplier
          ? ownStatus === 'queued' || ownStatus === 'running'
          : Number((data && data.active_count) || 0) > 0;
        if (isOff) {
          awaitsList = awaitsList || isWaiting;
          inFlight = false;
          scheduleNext(OFF_INTERVAL_MS);
          return;
        }
        if (!awaitsList) {
          inFlight = false;
          stopped = true;
          return;
        }
        if (jobBanner) {
          jobBanner.dataset.tone = 'progress';
          jobBanner.hidden = false;
        }

        let isTerminal = false;
        let progressKey = '';
        if (trackedBatch) {
          const batch = data && data.batch ? data.batch : null;
          if (!batch) {
            isTerminal = true;
          } else {
            updateBatchBanner(batch);
            const remaining = Number(batch.queued || 0) + Number(batch.running || 0);
            progressKey = `${batch.done || 0}/${batch.total || 0}/${batch.running || 0}`;
            isTerminal = remaining === 0;
          }
        } else if (trackedSupplier) {
          const jobLabel =
            own && own.job && typeof own.job.label === 'string' ? own.job.label.trim() : '';
          if (jobBanner && jobLabel && isWaiting) {
            lastBannerText = jobLabel;
            jobBanner.textContent = lastBannerText;
          }
          progressKey = `${ownStatus}:${jobLabel}`;
          isTerminal = !isWaiting;
        } else {
          if (data && data.batch) updateBatchBanner(data.batch);
          const activeCount = data ? Number(data.active_count || 0) : 0;
          progressKey = `${activeCount}/${data && data.batch ? data.batch.done : ''}`;
          isTerminal = !isWaiting;
        }

        inFlight = false;
        if (isTerminal) {
          finishTracking(trackedBatch ? data && data.batch : null);
          return;
        }
        if (progressKey !== lastProgressKey) {
          lastProgressKey = progressKey;
          unchangedPolls = 0;
        } else {
          unchangedPolls += 1;
        }
        const nextDelay = unchangedPolls >= 12 ? MAX_INTERVAL_MS : BASE_INTERVAL_MS;
        scheduleNext(nextDelay);
      } catch {
        inFlight = false;
        if (!stopped) handlePollError();
      }
    };

    if (retryBtn) {
      retryBtn.addEventListener('click', () => {
        if (stopped) return;
        errors = 0;
        unchangedPolls = 0;
        retryBtn.hidden = true;
        if (jobBanner) {
          jobBanner.hidden = bannerWasHidden;
          jobBanner.dataset.tone = 'progress';
          if (lastBannerText) jobBanner.textContent = lastBannerText;
        }
        pollOnce();
      });
    }

    scheduleNext(BASE_INTERVAL_MS);
  }

  // Collapsible searchable multi-supplier picker (Offers & Changes).
  for (const picker of document.querySelectorAll('[data-supplier-picker]')) {
    const searchInput = picker.querySelector('[data-picker-search]');
    const selectAllBtn = picker.querySelector('[data-picker-select-all]');
    const clearBtn = picker.querySelector('[data-picker-clear]');
    const countNode = picker.querySelector('[data-picker-count]');
    const options = [...picker.querySelectorAll('[data-picker-option]')].map((el) => ({
      el,
      checkbox: el.querySelector('input[type="checkbox"]'),
      blob: foldForMatch(el.dataset.search || el.textContent || ''),
    }));

    const syncCount = () => {
      if (!countNode) return;
      const selected = options.filter((o) => o.checkbox && o.checkbox.checked).length;
      if (selected === 0) {
        countNode.textContent = i18n.pickerAllLabel || '';
      } else if (i18n.pickerSelectedPattern) {
        countNode.textContent = i18n.pickerSelectedPattern.replace(
          '%(count)s',
          formatPanelNumber(BigInt(selected)),
        );
      }
    };

    if (searchInput) {
      searchInput.addEventListener('input', () => {
        const needle = foldForMatch(searchInput.value.trim());
        for (const opt of options) {
          opt.el.hidden = Boolean(needle && !opt.blob.includes(needle));
        }
      });
    }
    if (selectAllBtn) {
      selectAllBtn.addEventListener('click', () => {
        for (const opt of options) {
          if (!opt.el.hidden && opt.checkbox) opt.checkbox.checked = true;
        }
        syncCount();
        picker.dispatchEvent(new Event('change', { bubbles: true }));
      });
    }
    if (clearBtn) {
      clearBtn.addEventListener('click', () => {
        for (const opt of options) {
          if (opt.checkbox) opt.checkbox.checked = false;
        }
        syncCount();
        picker.dispatchEvent(new Event('change', { bubbles: true }));
      });
    }
    for (const opt of options) {
      if (opt.checkbox) opt.checkbox.addEventListener('change', syncCount);
    }
    // Removing a supplier's filter above the list unticks its box without a change event.
    document.addEventListener('supply:filters', syncCount);
  }

  // The directory: search, state and order without a new page, and a refresh inside one row.
  const dirRoot = document.querySelector('[data-supplier-directory]');
  if (dirRoot) {
    const dirTotal = Number.parseInt(dirRoot.dataset.dirTotal || '0', 10) || 0;
    const statusLinks = [...dirRoot.querySelectorAll('[data-dir-status]')];
    const dirForm = dirRoot.querySelector('[data-dir-form]');
    const dirSearch = dirRoot.querySelector('[data-dir-search]');
    const dirSort = dirRoot.querySelector('[data-dir-sort]');
    const tableWrap = dirRoot.querySelector('[data-dir-table-wrap]');
    const dirTable = dirRoot.querySelector('[data-dir-rows]');
    const dirCountNode = dirRoot.querySelector('[data-dir-results-count]');
    const dirEmptyNode = dirRoot.querySelector('[data-dir-empty]');
    const dirResetLink = dirRoot.querySelector('[data-dir-reset]');
    let statusUrl = dirRoot.dataset.statusUrl || '';

    const extractEntry = (el) => ({
      el,
      key: el.dataset.supplierKey || '',
      status: el.dataset.status || 'manual',
      blob: foldForMatch(el.dataset.search || el.textContent || ''),
      items: Number.parseInt(el.dataset.items || '0', 10) || 0,
      fetched: Number.parseInt(el.dataset.fetched || '0', 10) || 0,
      nameKey: foldForMatch(el.dataset.name || ''),
      order: Number.parseInt(el.dataset.order || '0', 10) || 0,
    });

    const rowEntries = [...dirRoot.querySelectorAll('[data-dir-row]')].map(extractEntry);
    const entriesByKey = new Map();
    for (const entry of rowEntries) entriesByKey.set(entry.key, [entry]);

    // The same order as `_directory_rows` in supplier_admin.py.
    const STATUS_RANKS = { attention: 0, stale: 1, fresh: 2, manual: 3 };
    const ALLOWED_STATUSES = new Set(['all', 'fresh', 'attention', 'stale', 'manual']);
    const ALLOWED_SORTS = new Set(['default', 'items_desc', 'recent', 'name']);
    const initialStatus = ALLOWED_STATUSES.has(dirRoot.dataset.initialStatus || '')
      ? dirRoot.dataset.initialStatus
      : 'all';
    const initialSort = ALLOWED_SORTS.has(dirRoot.dataset.initialSort || '')
      ? dirRoot.dataset.initialSort
      : 'default';
    const dirState = {
      status: initialStatus,
      q: dirRoot.dataset.initialQ || (dirSearch ? dirSearch.value : ''),
      sort: initialSort,
    };
    const pinnedVisibleKeys = new Set();

    const syncDirUrlAndNextInputs = () => {
      const url = new URL(window.location.href);
      if (dirState.status && dirState.status !== 'all') {
        url.searchParams.set('status', dirState.status);
      } else {
        url.searchParams.delete('status');
      }
      if (dirState.q.trim()) {
        url.searchParams.set('q', dirState.q.trim());
      } else {
        url.searchParams.delete('q');
      }
      if (dirState.sort && dirState.sort !== 'default') {
        url.searchParams.set('sort', dirState.sort);
      } else {
        url.searchParams.delete('sort');
      }
      const nextUrl = `${url.pathname}${url.search}`;
      try {
        window.history.replaceState(null, '', nextUrl);
      } catch {
        // Ignore history API restrictions.
      }
      // The rate leads back here too, to the list as it is filtered now.
      for (const nextInput of dirRoot.querySelectorAll(
        'form.supplier-refresh-form input[name="next"], input[data-list-url]',
      )) {
        nextInput.value = nextUrl;
      }
      // And so does each supplier's own page, to that supplier's row.
      for (const entry of rowEntries) {
        for (const link of entry.el.querySelectorAll('a[href*="return_to="]')) {
          const target = new URL(link.href);
          target.searchParams.set('return_to', `${nextUrl}#${entry.el.id}`);
          link.href = `${target.pathname}${target.search}${target.hash}`;
        }
      }
      for (const link of statusLinks) {
        const target = new URL(url);
        if (link.dataset.dirStatus === 'all') target.searchParams.delete('status');
        else target.searchParams.set('status', link.dataset.dirStatus);
        link.href = `${target.pathname}${target.search}`;
      }
    };

    const compareDirEntries = (a, b, mode) => {
      if (mode === 'items_desc' && a.items !== b.items) return b.items - a.items;
      if (mode === 'recent' && a.fetched !== b.fetched) return b.fetched - a.fetched;
      if (mode === 'name') {
        const cmp = compareCodePoints(a.nameKey, b.nameKey);
        if (cmp !== 0) return cmp;
      }
      if (mode === 'default' && a.status !== b.status) {
        return STATUS_RANKS[a.status] - STATUS_RANKS[b.status];
      }
      return a.order - b.order;
    };

    // The server has already sorted the rows it sent.
    let lastAppliedDirSort = initialSort;

    const applyDirFilters = ({ syncUrl = true } = {}) => {
      const needle = foldForMatch(dirState.q.trim());
      const sortChanged = dirState.sort !== lastAppliedDirSort;
      let shown = 0;
      for (const entry of rowEntries) {
        const okStatus =
          dirState.status === 'all' ||
          entry.status === dirState.status ||
          pinnedVisibleKeys.has(entry.key);
        const okSearch = !needle || entry.blob.includes(needle);
        entry.el.hidden = !(okStatus && okSearch);
        if (!entry.el.hidden) shown += 1;
      }
      if (sortChanged && dirTable) {
        const ordered = [...rowEntries].sort((a, b) => compareDirEntries(a, b, dirState.sort));
        const frag = document.createDocumentFragment();
        for (const entry of ordered) frag.appendChild(entry.el);
        dirTable.appendChild(frag);
      }
      lastAppliedDirSort = dirState.sort;

      for (const link of statusLinks) {
        if (link.dataset.dirStatus === dirState.status) {
          link.setAttribute('aria-current', 'page');
        } else {
          link.removeAttribute('aria-current');
        }
      }
      if (dirCountNode && i18n.dirShowingPattern) {
        dirCountNode.textContent = i18n.dirShowingPattern
          .replace('%(shown)s', formatPanelNumber(BigInt(shown)))
          .replace('%(total)s', formatPanelNumber(BigInt(dirTotal)));
        // A tab already says how many it holds, so the line is read out but not drawn for one.
        dirCountNode.classList.toggle('sr-only', !needle);
      }
      if (dirEmptyNode) dirEmptyNode.hidden = shown > 0;
      if (tableWrap) tableWrap.hidden = shown === 0;
      if (syncUrl) syncDirUrlAndNextInputs();
    };

    // A press with a modifier key still opens the link's own address in a new tab.
    const isPlainPress = (event) =>
      event.button === 0 && !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey);

    for (const link of statusLinks) {
      link.addEventListener('click', (event) => {
        if (!isPlainPress(event)) return;
        event.preventDefault();
        pinnedVisibleKeys.clear();
        const nextStatus = link.dataset.dirStatus || 'all';
        dirState.status = ALLOWED_STATUSES.has(nextStatus) ? nextStatus : 'all';
        applyDirFilters();
      });
    }
    if (dirForm) {
      // Typing already filters, so the button is only for a page without this script.
      dirForm.addEventListener('submit', (event) => event.preventDefault());
      const submitBtn = dirForm.querySelector('[data-dir-submit]');
      if (submitBtn) submitBtn.hidden = true;
    }
    if (dirSearch) {
      dirSearch.addEventListener('input', () => {
        pinnedVisibleKeys.clear();
        dirState.q = dirSearch.value;
        applyDirFilters();
      });
    }
    if (dirSort) {
      dirSort.addEventListener('change', () => {
        dirState.sort = dirSort.value;
        applyDirFilters();
      });
    }
    if (dirResetLink) {
      dirResetLink.addEventListener('click', (event) => {
        if (!isPlainPress(event)) return;
        event.preventDefault();
        pinnedVisibleKeys.clear();
        dirState.status = 'all';
        dirState.q = '';
        dirState.sort = 'default';
        if (dirSearch) dirSearch.value = '';
        if (dirSort) dirSort.value = 'default';
        applyDirFilters();
        if (dirSearch) dirSearch.focus();
      });
    }
    applyDirFilters({ syncUrl: false });

    // In-place overview count updates & per-supplier DOM synchronization.
    const updateOverviewCounts = (overview) => {
      if (!overview || typeof overview !== 'object') return;
      for (const node of dirRoot.querySelectorAll('[data-overview-count]')) {
        const key = node.dataset.overviewCount;
        if (!key || overview[key] === undefined || overview[key] === null) continue;
        node.textContent = formatPanelNumber(BigInt(overview[key]));
        node.closest('[data-dir-status]')?.toggleAttribute('data-empty', !Number(overview[key]));
      }
      const bulkForm = dirRoot.querySelector('[data-dir-bulk-retry-form]');
      if (bulkForm && overview.failed_connected_count !== undefined) {
        bulkForm.hidden = Number(overview.failed_connected_count) <= 0;
      }
      const walletCard = dirRoot.querySelector('[data-overview-wallet-card]');
      const walletTotal = dirRoot.querySelector('[data-overview-wallet-total]');
      if (walletCard && walletTotal && overview.wallet_totals_display !== undefined) {
        const display = String(overview.wallet_totals_display || '');
        walletTotal.textContent = display;
        walletCard.hidden = !display;
      }
    };

    const setSupplierRowPollRetryVisible = (supplierKey, visible) => {
      const entries = entriesByKey.get(supplierKey) || [];
      for (const entry of entries) {
        const btn = entry.el.querySelector('[data-supplier-row-poll-retry]');
        if (btn) btn.hidden = !visible;
      }
    };

    const renderSupplierWallet = (entry, sup) => {
      const cell = entry.el.querySelector('[data-supplier-wallet-cell]');
      if (!cell) return;
      const balance = String(sup.wallet_balance_display || '');
      cell.textContent = '';
      if (balance) {
        const val = document.createElement('bdi');
        val.dir = 'ltr';
        val.textContent = balance;
        cell.append(val, document.createTextNode(' '));
      }
      if (sup.wallet_error_code || !balance) {
        const note = document.createElement('span');
        note.className = 'offer__minor';
        if (sup.wallet_error_code) {
          note.dataset.tone = 'attention';
          note.textContent = (balance ? i18n.walletFailedLabel : i18n.walletUnavailableLabel) || '';
        } else {
          note.textContent = i18n.walletUnsetLabel || '';
        }
        cell.append(note);
      }
    };

    const renderSupplierDiffChips = (entry, sup) => {
      const wrap = entry.el.querySelector('[data-supplier-diff-chips]');
      if (!wrap) return;
      const chips = Array.isArray(sup.diff_chips) ? sup.diff_chips : [];
      wrap.textContent = '';
      for (const chip of chips) {
        if (!chip || !chip.label) continue;
        const fact = document.createElement('li');
        fact.textContent = chip.label;
        wrap.append(fact);
      }
      wrap.hidden = chips.length === 0;
    };

    const setSupplierFeedback = (supplierKey, message, tone = 'neutral') => {
      const entries = entriesByKey.get(supplierKey) || [];
      for (const entry of entries) {
        const node = entry.el.querySelector('[data-supplier-feedback]');
        if (!node) continue;
        node.textContent = message || '';
        node.dataset.tone = tone;
        node.hidden = !message;
      }
    };

    const applySupplierState = (sup, { feedbackMessage = '', feedbackTone = '' } = {}) => {
      if (!sup || !sup.key) return;
      const entries = entriesByKey.get(sup.key) || [];
      const jobStatus = sup.job ? sup.job.status : '';
      const jobLabel = sup.job && sup.job.label ? sup.job.label : '';
      const isJobActive = jobStatus === 'queued' || jobStatus === 'running';

      for (const entry of entries) {
        const prevStatus = entry.status;
        entry.status = sup.status_bucket || entry.status;
        entry.items = Number(sup.item_count || 0);
        entry.fetched = Number(sup.fetched_ts || 0);
        entry.el.dataset.status = entry.status;
        entry.el.dataset.items = String(entry.items);
        entry.el.dataset.fetched = String(entry.fetched);

        if (dirState.status === 'attention' && prevStatus === 'attention' && entry.status !== 'attention') {
          pinnedVisibleKeys.add(sup.key);
        }

        const freshPill = entry.el.querySelector('[data-supplier-freshness-pill]');
        if (freshPill) {
          freshPill.textContent = sup.state_label || '';
          freshPill.dataset.tone = sup.state_tone || 'neutral';
        }

        const jobPill = entry.el.querySelector('[data-supplier-job-pill]');
        if (jobPill) {
          if (isJobActive) jobPill.textContent = jobLabel;
          jobPill.hidden = !isJobActive;
        }

        const itemsCell = entry.el.querySelector('[data-supplier-items-cell]');
        if (itemsCell) {
          itemsCell.textContent = entry.items
            ? (i18n.offersPattern || '')
                .replace('%(available)s', sup.available_count_display || '')
                .replace('%(total)s', sup.item_count_display || '')
            : i18n.noOffers || '';
        }

        const fetchedCell = entry.el.querySelector('[data-supplier-fetched-cell]');
        if (fetchedCell && sup.fetched_at_display) {
          fetchedCell.textContent = sup.fetched_at_display;
        }
        renderSupplierWallet(entry, sup);
        renderSupplierDiffChips(entry, sup);

        const recoveryBox = entry.el.querySelector('[data-supplier-recovery]');
        if (recoveryBox) {
          recoveryBox.hidden = !sup.needs_recovery_box;
          const errNode = recoveryBox.querySelector('[data-supplier-error-text]');
          if (errNode) {
            errNode.textContent = sup.last_error_message || '';
            errNode.hidden = !sup.last_error_message;
          }
          const attemptWrap = recoveryBox.querySelector('[data-supplier-last-attempt]');
          const attemptVal = recoveryBox.querySelector('[data-supplier-last-attempt-val]');
          if (attemptWrap && attemptVal) {
            attemptVal.textContent = sup.last_attempted_display || '';
            attemptWrap.hidden = !sup.last_attempted_display;
          }
          const hintNode = recoveryBox.querySelector('[data-supplier-next-hint]');
          if (hintNode) {
            hintNode.textContent = sup.next_action_hint || '';
            hintNode.hidden = !sup.next_action_hint;
          }
        }

        const dropLink = entry.el.querySelector('[data-supplier-drop-link]');
        const retryForm = entry.el.querySelector('[data-supplier-retry-form]');
        const retryBtn = entry.el.querySelector('[data-supplier-retry-btn]');
        const isDropReview = sup.next_action_kind === 'drop_review';
        if (dropLink) {
          dropLink.hidden = !isDropReview;
        }
        if (retryForm) {
          retryForm.hidden = isDropReview;
        }
        if (retryBtn) {
          retryBtn.textContent =
            sup.next_action_label || (sup.has_error ? i18n.retryLabel : i18n.refreshLabel) || '';
          if (isJobActive) {
            retryBtn.disabled = true;
            delete retryBtn.dataset.waitSeconds;
            delete retryBtn.dataset.waitReason;
          } else if (sup.wait_seconds && Number(sup.wait_seconds) > 0) {
            armWaitButton(retryBtn, sup.wait_seconds, { reason: sup.wait_reason || '' });
          } else {
            armWaitButton(retryBtn, 0);
          }
        }
      }

      setSupplierRowPollRetryVisible(sup.key, false);
      if (feedbackMessage) {
        setSupplierFeedback(sup.key, feedbackMessage, feedbackTone || 'neutral');
      } else if (!isJobActive) {
        setSupplierFeedback(sup.key, '', 'neutral');
      }
      applyDirFilters({ syncUrl: false });
    };

    // Shared in-place directory poller for single-supplier retries (by exact job ID) and batch runs.
    const trackedSuppliers = new Map();
    let trackedBatch = dirRoot.dataset.trackedBatch || '';
    const jobBanner = dirRoot.querySelector('[data-supplier-job-banner]');
    const pollRetryBtn = dirRoot.querySelector('[data-supplier-poll-retry]');
    const BASE_INTERVAL_MS = 2000;
    const MAX_INTERVAL_MS = 5000;
    const REQUEST_TIMEOUT_MS = 10000;
    const ERROR_BACKOFF_MS = [5000, 10000];
    let pollTimer = null;
    let pollController = null;
    let pollInFlight = false;
    let programIsOff = Boolean(updatesOffNotice && !updatesOffNotice.hidden);
    let pollErrors = 0;
    let unchangedPolls = 0;
    let lastProgressKey = '';

    // Seed active suppliers already running on initial page load (when not owned by a batch).
    if (!trackedBatch) {
      for (const entry of rowEntries) {
        const pill = entry.el.querySelector('[data-supplier-job-pill]');
        if (pill && !pill.hidden && entry.key) {
          const initialJobId = Number.parseInt(entry.el.dataset.activeJobId || '0', 10) || 0;
          trackedSuppliers.set(entry.key, initialJobId);
        }
      }
    }

    const scheduleDirPoll = (delayMs) => {
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      pollTimer = window.setTimeout(pollDirOnce, delayMs);
    };

    const stripBatchFromUrls = () => {
      const pageUrl = new URL(window.location.href);
      if (pageUrl.searchParams.has('batch')) {
        pageUrl.searchParams.delete('batch');
        window.history.replaceState(null, '', `${pageUrl.pathname}${pageUrl.search}`);
      }
      if (statusUrl) {
        const sUrl = new URL(statusUrl, window.location.origin);
        if (sUrl.searchParams.has('batch')) {
          sUrl.searchParams.delete('batch');
          statusUrl = `${sUrl.pathname}${sUrl.search}`;
        }
      }
    };

    const stopDirPoll = () => {
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
        pollTimer = null;
      }
      if (pollController) {
        pollController.abort();
        pollController = null;
      }
      if (trackedBatch) {
        trackedBatch = '';
        stripBatchFromUrls();
      }
      if (jobBanner) jobBanner.hidden = true;
      if (pollRetryBtn) pollRetryBtn.hidden = true;
      for (const btn of dirRoot.querySelectorAll('[data-supplier-row-poll-retry]')) {
        btn.hidden = true;
      }
    };

    const fetchDirStatusWithTimeout = () => {
      const controller = typeof AbortController === 'function' ? new AbortController() : null;
      pollController = controller;
      const opts = {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      };
      if (controller) opts.signal = controller.signal;
      return new Promise((resolve, reject) => {
        const timerId = window.setTimeout(() => {
          if (controller) controller.abort();
          reject(new Error('poll_timeout'));
        }, REQUEST_TIMEOUT_MS);
        fetch(statusUrl, opts)
          .then((resp) => {
            if (!resp.ok) throw new Error('poll_http_error');
            return resp.json();
          })
          .then((data) => {
            window.clearTimeout(timerId);
            resolve(data);
          })
          .catch((err) => {
            window.clearTimeout(timerId);
            reject(err);
          });
      }).finally(() => {
        if (pollController === controller) pollController = null;
      });
    };

    const finishBatchTracking = (batch) => {
      stopDirPoll();
      showFreshList(dirRoot, jobBanner, batch);
    };

    const isStaleForTrackedJob = (supplierKey, sup) => {
      if (!trackedSuppliers.has(supplierKey)) return false;
      const expectedJobId = trackedSuppliers.get(supplierKey) || 0;
      if (expectedJobId <= 0) return false;
      const reportedJobId = sup && sup.job ? Number(sup.job.id || 0) : 0;
      return reportedJobId < expectedJobId;
    };

    const pollDirOnce = async () => {
      if (!statusUrl || pollInFlight) return;
      if (!programIsOff && !trackedBatch && trackedSuppliers.size === 0) {
        stopDirPoll();
        return;
      }
      pollInFlight = true;
      const hadBatch = Boolean(trackedBatch);
      try {
        const data = await fetchDirStatusWithTimeout();
        const hadTrackedSuppliers = trackedSuppliers.size > 0;
        pollErrors = 0;
        if (pollRetryBtn) pollRetryBtn.hidden = true;
        for (const btn of dirRoot.querySelectorAll('[data-supplier-row-poll-retry]')) {
          btn.hidden = true;
        }
        if (data && data.overview) updateOverviewCounts(data.overview);
        programIsOff = Boolean(data && data.updates_off);
        showUpdatesOff(programIsOff, jobBanner, data && data.batch);
        if (programIsOff) {
          pollInFlight = false;
          scheduleDirPoll(OFF_INTERVAL_MS);
          return;
        }

        const byKey = new Map();
        for (const sup of data && Array.isArray(data.suppliers) ? data.suppliers : []) {
          if (sup && sup.key) byKey.set(sup.key, sup);
        }

        const progressParts = [];
        if (trackedBatch && data && data.batch) {
          const b = data.batch;
          showBatchProgress(b, jobBanner);
          progressParts.push(`b:${b.done || 0}/${b.total || 0}/${b.running || 0}`);
          for (const sup of byKey.values()) {
            if (isStaleForTrackedJob(sup.key, sup)) continue;
            applySupplierState(sup);
          }
          if (Number(b.queued || 0) + Number(b.running || 0) === 0) {
            trackedBatch = '';
          }
        } else if (trackedBatch) {
          trackedBatch = '';
        }

        for (const [key, expectedJobId] of [...trackedSuppliers.entries()]) {
          const sup = byKey.get(key);
          if (!sup) {
            trackedSuppliers.delete(key);
            continue;
          }
          const reportedJobId = sup.job ? Number(sup.job.id || 0) : 0;
          if (expectedJobId > 0 && reportedJobId < expectedJobId) {
            // Older status response arrived after this retry POST created a newer job; keep polling.
            progressParts.push(`${key}:waiting:${expectedJobId}`);
            continue;
          }
          if (reportedJobId > expectedJobId) {
            trackedSuppliers.set(key, reportedJobId);
          }
          const st = sup.job ? sup.job.status : '';
          progressParts.push(`${key}:${reportedJobId}:${st}:${sup.last_error_code || ''}`);
          if (st === 'queued' || st === 'running') {
            applySupplierState(sup);
          } else {
            trackedSuppliers.delete(key);
            if (st === 'succeeded' && !sup.has_error) {
              applySupplierState(sup, {
                feedbackMessage: i18n.retryDoneMessage || '',
                feedbackTone: 'done',
              });
            } else {
              const failMsg =
                (sup.job && sup.job.error_message) ||
                sup.last_error_message ||
                i18n.retryFailedMessage ||
                '';
              applySupplierState(sup, {
                feedbackMessage: failMsg,
                feedbackTone: 'problem',
              });
            }
          }
        }

        pollInFlight = false;
        if (hadBatch && !trackedBatch) {
          if (!hadTrackedSuppliers && trackedSuppliers.size === 0) {
            finishBatchTracking(data && data.batch);
            return;
          }
          // Bulk batch finished while an individual retry was tracked: preserve in-place result/polling.
          stripBatchFromUrls();
          if (jobBanner) jobBanner.hidden = true;
        }
        if (!trackedBatch && trackedSuppliers.size === 0) {
          stopDirPoll();
          return;
        }
        const progressKey = progressParts.join('|');
        if (progressKey !== lastProgressKey) {
          lastProgressKey = progressKey;
          unchangedPolls = 0;
        } else {
          unchangedPolls += 1;
        }
        scheduleDirPoll(unchangedPolls >= 12 ? MAX_INTERVAL_MS : BASE_INTERVAL_MS);
      } catch {
        pollInFlight = false;
        pollErrors += 1;
        if (pollErrors >= 3) {
          if (jobBanner) {
            jobBanner.hidden = false;
            jobBanner.dataset.tone = 'attention';
            if (i18n.pollErrorText) jobBanner.textContent = i18n.pollErrorText;
          }
          if (pollRetryBtn) pollRetryBtn.hidden = false;
          for (const key of trackedSuppliers.keys()) {
            setSupplierFeedback(key, i18n.pollErrorText || '', 'attention');
            setSupplierRowPollRetryVisible(key, true);
          }
          return;
        }
        const backoff = ERROR_BACKOFF_MS[Math.min(pollErrors - 1, ERROR_BACKOFF_MS.length - 1)];
        scheduleDirPoll(backoff);
      }
    };

    const resumeStatusPoll = () => {
      pollErrors = 0;
      unchangedPolls = 0;
      if (pollRetryBtn) pollRetryBtn.hidden = true;
      for (const btn of dirRoot.querySelectorAll('[data-supplier-row-poll-retry]')) {
        btn.hidden = true;
      }
      for (const key of trackedSuppliers.keys()) {
        setSupplierFeedback(key, '', 'neutral');
      }
      if (jobBanner && !trackedBatch) {
        jobBanner.hidden = true;
      }
      pollDirOnce();
    };

    if (pollRetryBtn) {
      pollRetryBtn.addEventListener('click', resumeStatusPoll);
    }
    for (const rowPollBtn of dirRoot.querySelectorAll('[data-supplier-row-poll-retry]')) {
      rowPollBtn.addEventListener('click', resumeStatusPoll);
    }

    if (programIsOff || trackedBatch || trackedSuppliers.size > 0) {
      scheduleDirPoll(BASE_INTERVAL_MS);
    }

    // Intercept single-supplier retry/refresh forms for in-place execution.
    for (const form of dirRoot.querySelectorAll('[data-supplier-retry-form]')) {
      form.addEventListener('submit', async (event) => {
        const supplierKey = form.dataset.supplierKey || '';
        if (!supplierKey || !window.fetch) return;
        event.preventDefault();

        const entries = entriesByKey.get(supplierKey) || [];
        const buttons = entries
          .map((e) => e.el.querySelector('[data-supplier-retry-btn]'))
          .filter(Boolean);
        if (buttons.some((b) => b.disabled)) return;
        for (const btn of buttons) btn.disabled = true;

        const csrfInput = form.querySelector('input[name="csrfmiddlewaretoken"]');
        const body = new FormData(form);
        try {
          const resp = await fetch(form.action, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              Accept: 'application/json',
              'X-Requested-With': 'XMLHttpRequest',
              ...(csrfInput ? { 'X-CSRFToken': csrfInput.value } : {}),
            },
            body,
          });
          const data = await resp.json().catch(() => null);
          if (resp.ok && data && data.ok) {
            if (data.supplier) {
              const st = data.job ? data.job.status : '';
              const acceptedJobId = Number(data.job && data.job.id ? data.job.id : 0);
              if (st === 'queued' || st === 'running') {
                trackedSuppliers.set(supplierKey, acceptedJobId);
                applySupplierState(data.supplier);
                pollErrors = 0;
                unchangedPolls = 0;
                if (pollRetryBtn) pollRetryBtn.hidden = true;
                scheduleDirPoll(1200);
              } else if (st === 'succeeded' && !data.supplier.has_error) {
                trackedSuppliers.delete(supplierKey);
                applySupplierState(data.supplier, {
                  feedbackMessage: i18n.retryDoneMessage || '',
                  feedbackTone: 'done',
                });
                // Refresh overview counts once after synchronous completion.
                if (statusUrl) {
                  fetch(statusUrl, {
                    credentials: 'same-origin',
                    headers: { Accept: 'application/json' },
                  })
                    .then((r) => (r.ok ? r.json() : null))
                    .then((payload) => {
                      if (payload && payload.overview) updateOverviewCounts(payload.overview);
                    })
                    .catch(() => {});
                }
              } else {
                trackedSuppliers.delete(supplierKey);
                const failMsg =
                  (data.job && data.job.error_message) ||
                  data.supplier.last_error_message ||
                  i18n.retryFailedMessage ||
                  '';
                applySupplierState(data.supplier, {
                  feedbackMessage: failMsg,
                  feedbackTone: 'problem',
                });
              }
            }
          } else {
            const msg = (data && data.message) || i18n.retryNetworkError || '';
            const code = (data && data.code) || '';
            const waitSecs = data && data.wait_seconds ? Number(data.wait_seconds) : 0;
            setSupplierFeedback(
              supplierKey,
              msg,
              code === 'rate_limited' || code === 'cooldown' ? 'attention' : 'problem',
            );
            if (code === 'refresh_in_progress') {
              const existingJobId = trackedSuppliers.get(supplierKey) || 0;
              trackedSuppliers.set(supplierKey, existingJobId);
              scheduleDirPoll(1200);
            } else if (waitSecs > 0) {
              for (const btn of buttons) {
                armWaitButton(btn, waitSecs, { reason: code || '' });
              }
            } else {
              for (const btn of buttons) btn.disabled = false;
            }
          }
        } catch {
          setSupplierFeedback(supplierKey, i18n.retryNetworkError || '', 'problem');
          for (const btn of buttons) btn.disabled = false;
        }
      });
    }
  }
});
