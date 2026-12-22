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
  const defaultHint = i18n.rateHint || (rateHint ? rateHint.textContent : '');

  if (rateInput) {
    const syncEstimates = () => {
      if (rateServerError) rateServerError.hidden = true;
      const estimateNodes = document.querySelectorAll('[data-supplier-estimate]');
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
    const scope = btn.closest('[data-dir-item], [data-dir-row]');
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
    '[data-supplier-active-jobs="true"][data-status-url]:not([data-supplier-directory])',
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
    let errors = 0;
    let unchangedPolls = 0;
    let lastProgressKey = '';
    let lastBannerText = jobBanner ? jobBanner.textContent.trim() : '';

    const scheduleNext = (delayMs) => {
      if (stopped) return;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      pollTimer = window.setTimeout(pollOnce, delayMs);
    };

    const finishTracking = () => {
      stopped = true;
      if (pollTimer !== null) window.clearTimeout(pollTimer);
      if (activeController) {
        activeController.abort();
        activeController = null;
      }
      const url = new URL(window.location.href);
      if (url.searchParams.has('batch')) {
        url.searchParams.delete('batch');
        window.location.replace(url.toString());
      } else {
        window.location.reload();
      }
    };

    const handlePollError = () => {
      errors += 1;
      if (errors >= 3) {
        if (pollTimer !== null) window.clearTimeout(pollTimer);
        pollTimer = null;
        if (jobBanner) {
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
      if (jobBanner && batch && i18n.batchProgressPattern) {
        const doneNum = formatPanelNumber(BigInt(batch.done || 0));
        const totalNum = formatPanelNumber(BigInt(batch.total || 0));
        lastBannerText = i18n.batchProgressPattern
          .replace('%(done)s', doneNum)
          .replace('%(total)s', totalNum);
        jobBanner.textContent = lastBannerText;
      }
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
        if (jobBanner) jobBanner.dataset.tone = 'progress';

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
          const list = data && Array.isArray(data.suppliers) ? data.suppliers : [];
          const sup = list.find((entry) => entry && entry.key === trackedSupplier);
          const status = sup && sup.job ? sup.job.status : '';
          const jobLabel =
            sup && sup.job && typeof sup.job.label === 'string' ? sup.job.label.trim() : '';
          if (jobBanner && jobLabel && (status === 'queued' || status === 'running')) {
            lastBannerText = jobLabel;
            jobBanner.textContent = lastBannerText;
          }
          progressKey = `${status}:${jobLabel}`;
          isTerminal = status !== 'queued' && status !== 'running';
        } else {
          if (data && data.batch) updateBatchBanner(data.batch);
          const activeCount = data ? Number(data.active_count || 0) : 0;
          progressKey = `${activeCount}/${data && data.batch ? data.batch.done : ''}`;
          isTerminal = activeCount === 0;
        }

        inFlight = false;
        if (isTerminal) {
          finishTracking();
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
  }

  // Instant client-side search, status filter, sort, Cards/Table view toggle, and in-place retry on Directory.
  const dirRoot = document.querySelector('[data-supplier-directory]');
  if (dirRoot) {
    const dirTotal = Number.parseInt(dirRoot.dataset.dirTotal || '0', 10) || 0;
    const statusBtns = [...dirRoot.querySelectorAll('[data-dir-status]')];
    const statusTriggers = [...dirRoot.querySelectorAll('[data-dir-status-trigger]')];
    const attentionTile = dirRoot.querySelector('[data-attention-tile]');
    const dirSearch = dirRoot.querySelector('[data-dir-search]');
    const dirSort = dirRoot.querySelector('[data-dir-sort]');
    const viewBtns = [...dirRoot.querySelectorAll('[data-dir-view]')];
    const cardsWrap = dirRoot.querySelector('[data-dir-cards]');
    const tableWrap = dirRoot.querySelector('[data-dir-table-wrap]');
    const tbody = dirRoot.querySelector('[data-dir-tbody]');
    const dirCountNode = dirRoot.querySelector('[data-dir-results-count]');
    const dirEmptyNode = dirRoot.querySelector('[data-dir-empty]');
    const dirResetBtn = dirRoot.querySelector('[data-dir-reset]');
    const dirToolbar = dirRoot.querySelector('.supplier-dir-toolbar');
    let statusUrl = dirRoot.dataset.statusUrl || '';

    const extractEntry = (el) => ({
      el,
      key: el.dataset.supplierKey || '',
      status: el.dataset.status || 'manual',
      blob: foldForMatch(el.dataset.search || el.textContent || ''),
      items: Number.parseInt(el.dataset.items || '0', 10) || 0,
      fetched: Number.parseInt(el.dataset.fetched || '0', 10) || 0,
      nameKey: foldForMatch(el.dataset.name || ''),
      hasError: el.dataset.error === '1' ? 1 : 0,
      order: Number.parseInt(el.dataset.order || '0', 10) || 0,
    });

    const cardEntries = [...dirRoot.querySelectorAll('[data-dir-item]')].map(extractEntry);
    const rowEntries = [...dirRoot.querySelectorAll('[data-dir-row]')].map(extractEntry);
    const entriesByKey = new Map();
    for (const entry of [...cardEntries, ...rowEntries]) {
      if (!entry.key) continue;
      if (!entriesByKey.has(entry.key)) entriesByKey.set(entry.key, []);
      entriesByKey.get(entry.key).push(entry);
    }

    const VIEW_STORAGE_KEY = 'premshop_supplier_dir_view';
    const ALLOWED_STATUSES = new Set(['all', 'fresh', 'attention', 'stale', 'manual']);
    const ALLOWED_SORTS = new Set(['default', 'items_desc', 'recent', 'name', 'errors_first']);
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
      view: 'cards',
    };
    try {
      const savedView = window.localStorage.getItem(VIEW_STORAGE_KEY);
      if (savedView === 'table' || savedView === 'cards') dirState.view = savedView;
    } catch {
      // Ignore storage restrictions.
    }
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
      for (const nextInput of dirRoot.querySelectorAll('form.supplier-refresh-form input[name="next"]')) {
        nextInput.value = nextUrl;
      }
    };

    const compareDirEntries = (a, b, mode) => {
      if (mode === 'items_desc' && a.items !== b.items) return b.items - a.items;
      if (mode === 'recent' && a.fetched !== b.fetched) return b.fetched - a.fetched;
      if (mode === 'name') {
        const cmp = compareCodePoints(a.nameKey, b.nameKey);
        if (cmp !== 0) return cmp;
      }
      if (mode === 'errors_first' && a.hasError !== b.hasError) return b.hasError - a.hasError;
      return a.order - b.order;
    };

    const syncDirView = () => {
      const isTable = dirState.view === 'table';
      for (const btn of viewBtns) {
        btn.setAttribute('aria-pressed', String(btn.dataset.dirView === dirState.view));
      }
      if (cardsWrap && tableWrap) {
        const hasVisible = cardEntries.some((entry) => !entry.el.hidden);
        cardsWrap.hidden = isTable || !hasVisible;
        tableWrap.hidden = !isTable || !hasVisible;
      }
    };

    let lastAppliedDirSort = 'default';

    const applyDirFilters = ({ syncUrl = true } = {}) => {
      const needle = foldForMatch(dirState.q.trim());
      const sortChanged = dirState.sort !== lastAppliedDirSort;
      const filterAndOrder = (entries, parent) => {
        const visible = [];
        for (const entry of entries) {
          const okStatus =
            dirState.status === 'all' ||
            entry.status === dirState.status ||
            pinnedVisibleKeys.has(entry.key);
          const okSearch = !needle || entry.blob.includes(needle);
          const nextHidden = !(okStatus && okSearch);
          if (entry.el.hidden !== nextHidden) entry.el.hidden = nextHidden;
          if (!nextHidden) visible.push(entry);
        }
        if (sortChanged && parent) {
          const ordered = [...entries].sort((a, b) => compareDirEntries(a, b, dirState.sort));
          const frag = document.createDocumentFragment();
          for (const entry of ordered) frag.appendChild(entry.el);
          parent.appendChild(frag);
        }
        return visible.length;
      };

      const shown = filterAndOrder(cardEntries, cardsWrap);
      filterAndOrder(rowEntries, tbody);
      lastAppliedDirSort = dirState.sort;

      for (const btn of statusBtns) {
        if (btn.dataset.dirStatus === dirState.status) {
          btn.setAttribute('aria-current', 'true');
        } else {
          btn.removeAttribute('aria-current');
        }
      }
      for (const trigger of statusTriggers) {
        trigger.setAttribute(
          'aria-pressed',
          String(trigger.dataset.dirStatusTrigger === dirState.status),
        );
      }
      if (dirCountNode && i18n.dirShowingPattern) {
        dirCountNode.textContent = i18n.dirShowingPattern
          .replace('%(shown)s', formatPanelNumber(BigInt(shown)))
          .replace('%(total)s', formatPanelNumber(BigInt(dirTotal)));
      }
      if (dirEmptyNode) dirEmptyNode.hidden = shown > 0;
      syncDirView();
      if (syncUrl) syncDirUrlAndNextInputs();
    };

    const setDirStatus = (nextStatus, { scroll = false } = {}) => {
      pinnedVisibleKeys.clear();
      dirState.status = ALLOWED_STATUSES.has(nextStatus) ? nextStatus : 'all';
      applyDirFilters();
      if (scroll && dirToolbar) {
        dirToolbar.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    };

    for (const btn of statusBtns) {
      btn.addEventListener('click', () => {
        setDirStatus(btn.dataset.dirStatus || 'all');
      });
    }
    for (const trigger of statusTriggers) {
      trigger.addEventListener('click', () => {
        setDirStatus(trigger.dataset.dirStatusTrigger || 'attention', { scroll: true });
      });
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
    for (const btn of viewBtns) {
      btn.addEventListener('click', () => {
        const nextView = btn.dataset.dirView === 'table' ? 'table' : 'cards';
        dirState.view = nextView;
        try {
          window.localStorage.setItem(VIEW_STORAGE_KEY, nextView);
        } catch {
          // Ignore storage restrictions.
        }
        syncDirView();
      });
    }
    if (dirResetBtn) {
      dirResetBtn.addEventListener('click', () => {
        pinnedVisibleKeys.clear();
        dirState.status = 'all';
        dirState.q = '';
        dirState.sort = 'default';
        if (dirSearch) dirSearch.value = '';
        if (dirSort) dirSort.value = 'default';
        applyDirFilters();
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
      }
      if (attentionTile && overview.attention_count !== undefined) {
        const hasAttention = Number(overview.attention_count) > 0;
        attentionTile.classList.toggle('supplier-stat-card--out', hasAttention);
        const val = attentionTile.querySelector('[data-overview-count="attention_count"]');
        if (val) val.classList.toggle('supplier-stat--out', hasAttention);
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
      const balance = String(sup.wallet_balance_display || '');
      const hasWalletErr = Boolean(sup.wallet_error_code);
      const updated = String(sup.wallet_balance_updated_at_display || '');
      const walletRow = entry.el.querySelector('[data-supplier-wallet-row]');
      const walletCell = entry.el.querySelector('[data-supplier-wallet-cell]');
      if (!walletCell) return;
      walletCell.textContent = '';
      if (entry.el.matches('[data-dir-row]')) {
        if (balance) {
          const val = document.createElement('span');
          val.textContent = balance;
          walletCell.append(val);
          if (hasWalletErr) {
            walletCell.append(document.createTextNode(' '));
            const pill = document.createElement('span');
            pill.className = 'panel-pill';
            pill.dataset.tone = 'attention';
            pill.dir = 'rtl';
            pill.textContent = i18n.walletFailedLabel || '';
            walletCell.append(pill);
          }
        } else if (hasWalletErr) {
          const pill = document.createElement('span');
          pill.className = 'panel-pill';
          pill.dataset.tone = 'attention';
          pill.dir = 'rtl';
          pill.textContent = i18n.walletUnavailableLabel || '';
          walletCell.append(pill);
        } else {
          walletCell.textContent = '-';
        }
        return;
      }
      if (walletRow) walletRow.hidden = !balance && !hasWalletErr;
      if (balance) {
        const val = document.createElement('span');
        val.dir = 'ltr';
        val.textContent = balance;
        walletCell.append(val);
        if (hasWalletErr) {
          walletCell.append(document.createTextNode(' '));
          const pill = document.createElement('span');
          pill.className = 'panel-pill';
          pill.dataset.tone = 'attention';
          pill.textContent = i18n.walletFailedLabel || '';
          walletCell.append(pill);
        }
        if (updated) {
          walletCell.append(document.createTextNode(' '));
          const when = document.createElement('span');
          when.className = 'supplier-sold';
          when.textContent = updated;
          walletCell.append(when);
        }
      } else if (hasWalletErr) {
        const pill = document.createElement('span');
        pill.className = 'panel-pill';
        pill.dataset.tone = 'attention';
        pill.textContent = i18n.walletUnavailableLabel || '';
        walletCell.append(pill);
      }
    };

    const renderSupplierDiffChips = (entry, sup) => {
      const wrap = entry.el.querySelector('[data-supplier-diff-chips]');
      if (!wrap) return;
      const chips = Array.isArray(sup.diff_chips) ? sup.diff_chips : [];
      wrap.textContent = '';
      for (const chip of chips) {
        if (!chip || !chip.label) continue;
        const pill = document.createElement('span');
        pill.className = 'panel-pill';
        pill.dataset.tone = chip.tone || 'neutral';
        pill.textContent = chip.label;
        wrap.append(pill);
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
        entry.hasError = sup.has_error ? 1 : 0;
        entry.el.dataset.status = entry.status;
        entry.el.dataset.items = String(entry.items);
        entry.el.dataset.fetched = String(entry.fetched);
        entry.el.dataset.error = entry.hasError ? '1' : '0';

        if (dirState.status === 'attention' && prevStatus === 'attention' && entry.status !== 'attention') {
          pinnedVisibleKeys.add(sup.key);
        }

        const freshPill = entry.el.querySelector('[data-supplier-freshness-pill]');
        if (freshPill) {
          freshPill.textContent = sup.freshness_label || '';
          freshPill.dataset.tone = sup.freshness_tone || 'neutral';
        }

        const jobPill = entry.el.querySelector('[data-supplier-job-pill]');
        if (jobPill) {
          if (isJobActive) {
            jobPill.textContent = jobLabel;
            jobPill.dataset.tone = 'progress';
            jobPill.hidden = false;
          } else if (feedbackTone === 'done' && jobStatus === 'succeeded') {
            jobPill.textContent = jobLabel || i18n.retryDoneMessage || '';
            jobPill.dataset.tone = 'done';
            jobPill.hidden = false;
          } else {
            jobPill.hidden = true;
          }
        }

        const itemsCell = entry.el.querySelector('[data-supplier-items-cell]');
        if (itemsCell) {
          const itemStr = sup.item_count_display || formatPanelNumber(BigInt(entry.items));
          const avail = Number(sup.available_count || 0);
          const availStr = sup.available_count_display || formatPanelNumber(BigInt(avail));
          if (entry.el.matches('[data-dir-row]')) {
            itemsCell.textContent = '';
            itemsCell.append(document.createTextNode(itemStr));
            if (avail > 0) {
              const span = document.createElement('span');
              span.className = 'supplier-sold';
              span.textContent = ` (${availStr})`;
              itemsCell.append(span);
            }
          } else {
            const availPart = avail > 0 ? ` (${availStr} ${i18n.availUnit || ''})` : '';
            itemsCell.textContent = `${itemStr} ${i18n.itemUnit || ''}${availPart}`.trim();
          }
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
          const successVal = recoveryBox.querySelector('[data-supplier-last-success-val]');
          if (successVal && sup.fetched_at_display) {
            successVal.textContent = sup.fetched_at_display;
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
          if (sup.drop_review_url) dropLink.href = sup.drop_review_url;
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
    let pollErrors = 0;
    let unchangedPolls = 0;
    let lastProgressKey = '';

    // Seed active suppliers already running on initial page load (when not owned by a batch).
    if (!trackedBatch) {
      for (const entry of cardEntries) {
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

    const finishBatchTracking = () => {
      stopDirPoll();
      const url = new URL(window.location.href);
      if (url.searchParams.has('batch')) {
        url.searchParams.delete('batch');
        window.location.replace(url.toString());
      } else {
        window.location.reload();
      }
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
      if (!trackedBatch && trackedSuppliers.size === 0) {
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

        const byKey = new Map();
        for (const sup of data && Array.isArray(data.suppliers) ? data.suppliers : []) {
          if (sup && sup.key) byKey.set(sup.key, sup);
        }

        const progressParts = [];
        if (trackedBatch && data && data.batch) {
          const b = data.batch;
          if (jobBanner && i18n.batchProgressPattern) {
            jobBanner.hidden = false;
            jobBanner.dataset.tone = 'progress';
            jobBanner.textContent = i18n.batchProgressPattern
              .replace('%(done)s', formatPanelNumber(BigInt(b.done || 0)))
              .replace('%(total)s', formatPanelNumber(BigInt(b.total || 0)));
          }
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
            finishBatchTracking();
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

    if (trackedBatch || trackedSuppliers.size > 0) {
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
