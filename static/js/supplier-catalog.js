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
        if (!group.hidden) group.open = shouldOpen;
      }
    });
  }

  // Gentle polling only while a background refresh job is active on this page.
  const pollingRoot = document.querySelector('[data-supplier-active-jobs="true"][data-status-url]');
  if (pollingRoot) {
    const statusUrl = pollingRoot.dataset.statusUrl;
    let polls = 0;
    let errors = 0;
    const maxPolls = 72; // ~180s at 2.5s interval
    const pollTimer = window.setInterval(async () => {
      polls += 1;
      if (polls > maxPolls) {
        window.clearInterval(pollTimer);
        return;
      }
      try {
        const resp = await fetch(statusUrl, {
          credentials: 'same-origin',
          headers: { Accept: 'application/json' },
        });
        if (!resp.ok) {
          errors += 1;
          if (errors >= 3) window.clearInterval(pollTimer);
          return;
        }
        errors = 0;
        const data = await resp.json();
        if (data && data.active_count === 0) {
          window.clearInterval(pollTimer);
          window.location.reload();
        }
      } catch {
        errors += 1;
        if (errors >= 3) window.clearInterval(pollTimer);
      }
    }, 2500);
  }

  // Instant client-side filtering, section switching, and sorting when the full snapshot is loaded.
  const pageRoot = document.querySelector('[data-supplier-page]');
  const filterForm = document.querySelector('[data-supplier-filter-form]');
  if (pageRoot && filterForm) {
    const isFullSnapshot = pageRoot.dataset.fullSnapshot === 'true';
    const searchInput = document.getElementById('supplier-q');
    const stockSelect = document.getElementById('supplier-stock');
    const warrantySelect = document.getElementById('supplier-warranty');
    const typeSelect = document.getElementById('supplier-type');
    const sortSelect = document.getElementById('supplier-sort');

    if (!isFullSnapshot) {
      // On a pre-narrowed deep link, keep the visible Apply Filters button for explicit submit.
      return;
    }

    const MAX_QUERY_CODEPOINTS = 120;

    const clampQuery = (value) =>
      Array.from(String(value || '').replace(/\u0000/g, '').trim())
        .slice(0, MAX_QUERY_CODEPOINTS)
        .join('')
        .trim();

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

    filterForm.dataset.instantActive = 'true';
    const baseUrl = pageRoot.dataset.baseUrl || window.location.pathname;
    const pageFreshness = pageRoot.dataset.supplierFreshness || 'never';
    const totalItems = Number.parseInt(pageRoot.dataset.totalItems || '0', 10) || 0;
    const resultsCountNode = document.querySelector('[data-supplier-results-count]');
    const emptyFilterNode = document.querySelector('[data-supplier-empty-filter]');
    const resetLinks = [...document.querySelectorAll('[data-supplier-reset]')];
    const sectionPills = [...document.querySelectorAll('[data-section-pill]')];

    const priceToMicros = (priceStr) => {
      const cleaned = String(priceStr || '0').trim();
      const [whole, frac = ''] = cleaned.split('.');
      const padded = frac.slice(0, 4).padEnd(4, '0');
      return BigInt((whole || '0') + padded);
    };

    const formatUsd = (priceStr) => {
      const raw = String(priceStr || '0');
      if (!raw.includes('.')) return `$${raw}.00`;
      const [whole, frac] = raw.split('.');
      return `$${whole}.${frac.length < 2 ? frac.padEnd(2, '0') : frac}`;
    };

    const stockRank = { in_stock: 0, manual: 1, unknown: 2, out_of_stock: 3 };

    const groups = [...document.querySelectorAll('details.supplier-group')].map((el) => ({
      el,
      key: el.dataset.groupSection || '',
      listEl: el.querySelector('.supplier-list'),
      countEl: el.querySelector('[data-group-count]'),
      availEl: el.querySelector('[data-group-avail]'),
      rangeEl: el.querySelector('[data-group-range]'),
    }));

    const records = [...document.querySelectorAll('article.supplier-item')].map((el) => {
      const descText = el.querySelector('.supplier-desc')?.textContent || '';
      const minDaysRaw = el.dataset.warrantyMinDays;
      return {
        el,
        section: el.dataset.section || 'other',
        stock: el.dataset.stock || 'unknown',
        available: Number.parseInt(el.dataset.available || '-1', 10),
        warranty: el.dataset.warranty || 'unknown',
        warrantyMinDays:
          minDaysRaw !== undefined && minDaysRaw !== '' ? Number.parseInt(minDaysRaw, 10) : null,
        type: el.dataset.type || '',
        hasUsd: el.dataset.hasUsd !== 'false',
        currency: el.dataset.currency || 'USD',
        inferredOos: el.dataset.inferredOos === 'true',
        priceStr: el.dataset.price || '0',
        priceMicros: priceToMicros(el.dataset.price || '0'),
        sold: Number.parseInt(el.dataset.sold || '0', 10) || 0,
        sourceIndex: Number.parseInt(el.dataset.sourceIndex || '0', 10) || 0,
        id: el.dataset.id || '',
        nameKey: el.dataset.nameSortKey || foldForMatch(el.dataset.name || ''),
        haystack: foldForMatch(`${el.dataset.name || ''} ${el.dataset.id || ''} ${descText}`),
      };
    });

    const activePill = sectionPills.find((p) => p.getAttribute('aria-current') === 'true');
    const state = {
      section: activePill ? activePill.dataset.sectionPill || 'all' : 'all',
      q: searchInput ? clampQuery(searchInput.value) : '',
      stock: stockSelect ? stockSelect.value : 'all',
      warranty: warrantySelect ? warrantySelect.value : 'all',
      type: typeSelect ? typeSelect.value : 'all',
      sort: sortSelect ? sortSelect.value : 'supplier',
    };

    const matchesWarranty = (rec, wanted) => {
      if (wanted === 'all') return true;
      if (rec.warranty === wanted) return true;
      if (rec.warranty === 'conditional' && rec.warrantyMinDays !== null) {
        if (wanted === 'days_28_plus') return rec.warrantyMinDays >= 28;
        if (wanted === 'days_8_27') return rec.warrantyMinDays >= 8 && rec.warrantyMinDays <= 27;
        if (wanted === 'short') return rec.warrantyMinDays < 8;
      }
      return false;
    };

    const matchesStock = (rec, wanted) => {
      if (wanted === 'all') return true;
      if (wanted === 'available') return rec.stock === 'in_stock' || rec.stock === 'manual';
      return rec.stock === wanted;
    };

    const compareTie = (a, b) => {
      if (a.sourceIndex !== b.sourceIndex) return a.sourceIndex - b.sourceIndex;
      return compareCodePoints(a.id, b.id);
    };

    const offerTier = (rec) => {
      const isVerifiedFresh = pageFreshness === 'fresh' && !rec.inferredOos;
      if (isVerifiedFresh && rec.stock === 'in_stock' && rec.hasUsd) return 0;
      if (isVerifiedFresh && rec.stock === 'manual' && rec.hasUsd) return 1;
      if (!isVerifiedFresh && (rec.stock === 'in_stock' || rec.stock === 'manual') && rec.hasUsd) {
        return 2;
      }
      if (rec.stock === 'unknown' && rec.hasUsd) return 3;
      if ((rec.stock === 'in_stock' || rec.stock === 'manual' || rec.stock === 'unknown') && !rec.hasUsd) {
        return 4;
      }
      return 5;
    };

    const compareRecords = (a, b, sortKey) => {
      if (sortKey === 'cheapest_available') {
        const ta = offerTier(a);
        const tb = offerTier(b);
        if (ta !== tb) return ta - tb;
        if (a.hasUsd && b.hasUsd && a.priceMicros !== b.priceMicros) {
          return a.priceMicros < b.priceMicros ? -1 : 1;
        }
        if (a.currency !== b.currency) return compareCodePoints(a.currency, b.currency);
        if (a.priceMicros !== b.priceMicros) return a.priceMicros < b.priceMicros ? -1 : 1;
        return compareTie(a, b);
      }
      if (sortKey === 'sold' && a.sold !== b.sold) return b.sold - a.sold;
      if (sortKey === 'price_asc') {
        if (a.hasUsd !== b.hasUsd) return a.hasUsd ? -1 : 1;
        if (a.hasUsd && b.hasUsd && a.priceMicros !== b.priceMicros) {
          return a.priceMicros < b.priceMicros ? -1 : 1;
        }
        if (a.currency !== b.currency) return compareCodePoints(a.currency, b.currency);
        if (a.priceMicros !== b.priceMicros) return a.priceMicros < b.priceMicros ? -1 : 1;
      }
      if (sortKey === 'price_desc') {
        if (a.hasUsd !== b.hasUsd) return a.hasUsd ? -1 : 1;
        if (a.hasUsd && b.hasUsd && a.priceMicros !== b.priceMicros) {
          return a.priceMicros > b.priceMicros ? -1 : 1;
        }
        if (a.currency !== b.currency) return compareCodePoints(a.currency, b.currency);
        if (a.priceMicros !== b.priceMicros) return a.priceMicros > b.priceMicros ? -1 : 1;
      }
      if (sortKey === 'stock') {
        const ra = stockRank[a.stock] ?? 4;
        const rb = stockRank[b.stock] ?? 4;
        if (ra !== rb) return ra - rb;
        if (a.available !== b.available) return b.available - a.available;
      }
      if (sortKey === 'name') {
        const cmp = compareCodePoints(a.nameKey, b.nameKey);
        if (cmp !== 0) return cmp;
      }
      return compareTie(a, b);
    };

    const syncUrl = () => {
      const params = new URLSearchParams();
      if (state.section !== 'all') params.set('section', state.section);
      if (state.q) params.set('q', state.q);
      if (state.stock !== 'all') params.set('stock', state.stock);
      if (state.warranty !== 'all') params.set('warranty', state.warranty);
      if (state.type !== 'all') params.set('type', state.type);
      if (state.sort !== 'supplier') params.set('sort', state.sort);
      const qs = params.toString();
      const target = qs ? `${baseUrl}?${qs}` : baseUrl;
      window.history.replaceState(null, '', target);
    };

    const applyFilters = () => {
      const needle = foldForMatch(state.q);
      const sectionCounts = Object.create(null);
      let preSectionTotal = 0;
      const bySection = new Map();

      for (const rec of records) {
        const passes =
          matchesStock(rec, state.stock) &&
          matchesWarranty(rec, state.warranty) &&
          (state.type === 'all' || rec.type === state.type) &&
          (!needle || rec.haystack.includes(needle));

        if (passes) {
          preSectionTotal += 1;
          sectionCounts[rec.section] = (sectionCounts[rec.section] || 0) + 1;
        }
        const visible = passes && (state.section === 'all' || rec.section === state.section);
        rec.el.hidden = !visible;
        if (visible) {
          let bucket = bySection.get(rec.section);
          if (!bucket) {
            bucket = [];
            bySection.set(rec.section, bucket);
          }
          bucket.push(rec);
        }
      }

      let matchedCount = 0;
      for (const group of groups) {
        const visibleRecs = bySection.get(group.key) || [];
        group.el.hidden = visibleRecs.length === 0;
        if (visibleRecs.length === 0) continue;
        matchedCount += visibleRecs.length;

        visibleRecs.sort((a, b) => compareRecords(a, b, state.sort));
        if (group.listEl) {
          for (const rec of visibleRecs) {
            group.listEl.appendChild(rec.el);
          }
        }
        if (group.countEl) {
          group.countEl.textContent = `${formatPanelNumber(BigInt(visibleRecs.length))} ${i18n.itemUnit || ''}`.trim();
        }
        if (group.availEl) {
          const availCount = visibleRecs.filter(
            (r) => r.stock === 'in_stock' || r.stock === 'manual',
          ).length;
          group.availEl.textContent = `${formatPanelNumber(BigInt(availCount))} ${i18n.availUnit || ''}`.trim();
        }
        if (group.rangeEl) {
          const usdRecs = visibleRecs.filter((r) => r.hasUsd);
          if (usdRecs.length === 0) {
            group.rangeEl.hidden = true;
          } else {
            group.rangeEl.hidden = false;
            let minRec = usdRecs[0];
            let maxRec = usdRecs[0];
            for (const rec of usdRecs) {
              if (rec.priceMicros < minRec.priceMicros) minRec = rec;
              if (rec.priceMicros > maxRec.priceMicros) maxRec = rec;
            }
            group.rangeEl.textContent =
              minRec.priceMicros === maxRec.priceMicros
                ? formatUsd(minRec.priceStr)
                : `${formatUsd(minRec.priceStr)} – ${formatUsd(maxRec.priceStr)}`;
          }
        }
      }

      for (const pill of sectionPills) {
        const key = pill.dataset.sectionPill || 'all';
        const count = key === 'all' ? preSectionTotal : sectionCounts[key] || 0;
        const countNode = pill.querySelector('[data-pill-count]');
        if (countNode) countNode.textContent = formatPanelNumber(BigInt(count));
        if (key === state.section) {
          pill.setAttribute('aria-current', 'true');
        } else {
          pill.removeAttribute('aria-current');
        }
        pill.hidden = key !== 'all' && count === 0 && state.section !== key;
      }

      if (resultsCountNode && i18n.showingPattern) {
        resultsCountNode.textContent = i18n.showingPattern
          .replace('%(shown)s', formatPanelNumber(BigInt(matchedCount)))
          .replace('%(total)s', formatPanelNumber(BigInt(totalItems)));
      }
      if (emptyFilterNode) emptyFilterNode.hidden = matchedCount > 0;

      const hasActive =
        state.section !== 'all' ||
        Boolean(state.q) ||
        state.stock !== 'all' ||
        state.warranty !== 'all' ||
        state.type !== 'all' ||
        state.sort !== 'supplier';
      for (const link of resetLinks) {
        link.hidden = !hasActive;
      }
      syncUrl();
    };

    filterForm.addEventListener('submit', (event) => {
      event.preventDefault();
      state.q = searchInput ? clampQuery(searchInput.value) : '';
      applyFilters();
    });
    if (searchInput) {
      searchInput.addEventListener('input', () => {
        state.q = clampQuery(searchInput.value);
        applyFilters();
      });
    }
    if (stockSelect) {
      stockSelect.addEventListener('change', () => {
        state.stock = stockSelect.value;
        applyFilters();
      });
    }
    if (warrantySelect) {
      warrantySelect.addEventListener('change', () => {
        state.warranty = warrantySelect.value;
        applyFilters();
      });
    }
    if (typeSelect) {
      typeSelect.addEventListener('change', () => {
        state.type = typeSelect.value;
        applyFilters();
      });
    }
    if (sortSelect) {
      sortSelect.addEventListener('change', () => {
        state.sort = sortSelect.value;
        applyFilters();
      });
    }
    for (const pill of sectionPills) {
      pill.addEventListener('click', (event) => {
        event.preventDefault();
        state.section = pill.dataset.sectionPill || 'all';
        applyFilters();
      });
    }
    for (const link of resetLinks) {
      link.addEventListener('click', (event) => {
        event.preventDefault();
        state.section = 'all';
        state.q = '';
        state.stock = 'all';
        state.warranty = 'all';
        state.type = 'all';
        state.sort = 'supplier';
        if (searchInput) searchInput.value = '';
        if (stockSelect) stockSelect.value = 'all';
        if (warrantySelect) warrantySelect.value = 'all';
        if (typeSelect) typeSelect.value = 'all';
        if (sortSelect) sortSelect.value = 'supplier';
        applyFilters();
      });
    }
  }
});
