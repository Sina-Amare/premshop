// The panel's own behaviour, on every panel page (UNFOLD["SCRIPTS"] in config/settings/base.py).
(() => {
  "use strict";

  const PERSIAN = "۰۱۲۳۴۵۶۷۸۹";
  const toPersian = (text) => String(text).replace(/[0-9]/g, (d) => PERSIAN[Number(d)]);
  const toLatin = (text) =>
    String(text)
      .replace(/[۰-۹]/g, (d) => String(PERSIAN.indexOf(d)))
      .replace(/[٠-٩]/g, (d) => String(d.charCodeAt(0) - 0x0660));

  // The language switch's English side keeps its own digits and names.
  const persianPanel = () => document.documentElement.lang.startsWith("fa");

  // apps.core.formatting.panel_toman, which test_admin_browser.py holds this to:
  // Persian digits, a Latin comma every three, «تومان».
  const toman = (value, isShopPrice) => {
    // A field grouped as it is typed (data-format="amount") still reads as its number;
    // otherwise the preview vanishes on blur and the button under it jumps.
    const digits = toLatin(value).replace(/,/g, "").trim();
    if (!/^[0-9]+$/.test(digits)) return "";
    const whole = BigInt(digits);
    // The shop would give the plan away, so its own word warns. A cost of zero is a figure.
    if (whole === 0n && isShopPrice) return persianPanel() ? "رایگان" : "Free";
    const grouped = whole.toString().replace(/\B(?=([0-9]{3})+$)/g, ",");
    return persianPanel() ? `${toPersian(grouped)} تومان` : `${grouped} toman`;
  };

  // Every money field is a `*_price` or marked data-money (ADR-0005). A price
  // typed without separators is one missing zero away from selling at a tenth,
  // so the amount is shown under the field as the shop will print it. A date
  // gets the same from panel-date.js, which comes with the date boxes.
  const PREVIEWS = [
    { selector: 'input[name$="_price"], input[data-money]', show: toman, className: "money-preview" },
  ];
  const isShopPrice = (input) => /(sale|promo)_price$/.test(input.name);
  // A discount code's value is toman only when its kind is a fixed amount.
  const notMoney = (input) => input.name === "value" && input.form?.elements.kind?.value === "percent";

  const showUnder = (input, { show, className }) => {
    if (input.name.includes("__prefix__")) return;
    let preview = input.parentElement.querySelector(`:scope > .${className}`);
    if (!preview) {
      preview = document.createElement("div");
      preview.className = className;
      input.after(preview);
    }
    preview.textContent =
      show === toman && notMoney(input) ? "" : show(input.value, isShopPrice(input));
    preview.hidden = preview.textContent === "";
  };

  const refresh = (event) => {
    if (event.target.name === "kind" && event.target.form?.elements.value) {
      showUnder(event.target.form.elements.value, PREVIEWS[0]);
    }
    if (!(event.target instanceof HTMLInputElement)) return;
    for (const kind of PREVIEWS) {
      if (event.target.matches(kind.selector)) showUnder(event.target, kind);
    }
  };

  // A page that came back from a failed save holds everything the operator
  // typed and none of it is saved. Unfold's warning arms on the first edit
  // after a page loads, which on this page is none, so leaving lost the work
  // without a word.
  const holdUnsavedWork = () => {
    const form = document.querySelector("form.warn-unsaved-form");
    if (!form || !(form.querySelector(".errornote") || form.hasAttribute("data-holds-typed"))) return;
    const hold = (event) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", hold);
    form.addEventListener("submit", () => window.removeEventListener("beforeunload", hold));
  };

  // On a slow line nothing seems to happen after a press, and a second one would store the same
  // plan or supplier twice. A form on its way is not sent again, whichever button is pressed.
  // It answers again once its page comes back or its sending is stopped, and in any case after
  // a while: a file, an empty answer or an older browser's stop button tells the page nothing.
  // On the window, so a script that sends the form itself has already said so.
  const SENDING_FOR_MS = 30_000;
  let sentAt = new WeakMap();
  const canSendAgain = () => { sentAt = new WeakMap(); };
  window.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.getAttribute("method")?.toLowerCase() !== "post") return;
    if (event.timeStamp - sentAt.get(form) < SENDING_FOR_MS) event.preventDefault();
    else sentAt.set(form, event.timeStamp);
  });
  window.addEventListener("pageshow", canSendAgain);
  // A stopped sending ends in an error and nothing after it. A jump on the page, or this form
  // taking the place of a slow link, ends in the same error with a new navigation behind it.
  let stopped;
  window.navigation?.addEventListener("navigateerror", () => { stopped = setTimeout(canSendAgain, 200); });
  window.navigation?.addEventListener("navigate", () => clearTimeout(stopped));

  // The same failed save renders the saved rows in their stored order, while
  // each row's `sort_order` still holds the operator's drag. Saved as shown,
  // the shop would list them in an order nobody saw, so they are put back in
  // the order they will be saved in. Rows not saved yet stay where they are.
  const showTheOrderThatSaves = () => {
    if (!document.querySelector(".errornote")) return;
    const order = (row) => Number(row.querySelector('input[name$="-sort_order"]')?.value);
    const inlines = new Map();
    document.querySelectorAll(".form-group.original").forEach((row) => {
      if (Number.isNaN(order(row))) return;
      inlines.set(row.parentNode, [...(inlines.get(row.parentNode) || []), row]);
    });
    inlines.forEach((rows, parent) => {
      const after = rows[rows.length - 1].nextSibling;
      [...rows]
        .sort((a, b) => order(a) - order(b))
        .forEach((row) => parent.insertBefore(row, after));
    });
  };

  // Numbers Django and Unfold write with Latin digits, on load and again on
  // every tick or added row: the selection count, the number on an unsaved
  // inline row, a search's count of results, the palette's count of matches, how many
  // choices a picker's search hides, and a long list's page numbers, whose links keep
  // the Latin number Django reads.
  const LATIN_NUMBERS =
    ".action-counter, .stacked-counter, h1 .text-subtle, [data-page-number], #command-results-note," +
    " .list-footer-display";
  const persianNumbers = () => {
    if (!persianPanel()) return;
    document.querySelectorAll(LATIN_NUMBERS).forEach((element) => {
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const text = toPersian(node.data);
        if (text !== node.data) node.data = text;
      }
    });
  };

  // Material Symbols draw each icon from a word, and a screen reader reads the
  // word: «add», «search», «calendar_today». The icon is hidden from it, and a
  // control that was nothing but an icon is named by its title or in Persian.
  // One with neither keeps its word: a link with no name at all is worse.
  const ICON = ".material-symbols-outlined";
  const ICON_NAMES = {
    search: ["جستجو", "Search"],
    download: ["دریافت تصویر", "Download the image"],
    storefront: ["خانه", "Home"],
    more_horiz: ["گزینه‌های بیشتر", "More options"],
    light_mode: ["روشن", "Light"],
    dark_mode: ["تیره", "Dark"],
    computer: ["سیستم", "System"],
  };
  const hasWordsOfItsOwn = (control) => {
    const walker = document.createTreeWalker(control, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node.data.trim() && !node.parentElement.closest(ICON)) return true;
    }
    return false;
  };
  const quietIcons = () => {
    document.querySelectorAll(ICON).forEach((icon) => {
      if (icon.hasAttribute("aria-hidden")) return;
      const control = icon.closest("a, button");
      const named =
        !control ||
        control.title ||
        control.hasAttribute("aria-label") ||
        hasWordsOfItsOwn(control);
      if (!named) {
        const names = ICON_NAMES[icon.textContent.trim()];
        if (!names) return;
        control.setAttribute("aria-label", names[persianPanel() ? 0 : 1]);
      }
      icon.setAttribute("aria-hidden", "true");
    });
  };

  // A box named only by its placeholder has no name once something is typed in
  // it: the list's search.
  const nameFields = () => {
    const search = document.getElementById("searchbar");
    if (search && !search.hasAttribute("aria-label") && search.placeholder) {
      search.setAttribute("aria-label", search.placeholder);
    }
  };

  // Keep private customer/order/payment records out of browser-stored palette history.
  const PRIVATE_HISTORY_PATH =
    /\/(?:accounts\/user|accounts\/panelsigninevent|orders\/order|payments\/payment|notifications\/notification|core\/mailattempt|core\/smsattempt)\//;
  const scrubPrivateCommandHistory = () => {
    try {
      const raw = localStorage.getItem("commandHistory");
      if (!raw) return;
      const items = JSON.parse(raw);
      if (!Array.isArray(items)) return;
      const filtered = items.filter((item) => {
        const link = typeof item?.link === "string" ? item.link : "";
        return !PRIVATE_HISTORY_PATH.test(link);
      });
      if (filtered.length !== items.length) {
        localStorage.setItem("commandHistory", JSON.stringify(filtered));
      }
    } catch {
      // Ignore storage restrictions or malformed JSON.
    }
  };
  scrubPrivateCommandHistory();

  // Command palette (Ctrl+K) clear and stale-response guards: clearing the field must reset
  // results and keyboard selection immediately and discard any pending response for old text.
  let commandSearchGen = 0;
  const resetCommandPaletteState = (scope) => {
    commandSearchGen += 1;
    const input = scope?.$refs?.searchInputCommand || document.getElementById("search-input-command");
    if (input && window.htmx) {
      window.htmx.trigger(input, "htmx:abort");
    }
    const results = scope?.el || document.getElementById("command-results");
    if (results) results.innerHTML = "";
    const note = document.getElementById("command-results-note");
    if (note) note.innerHTML = "";
    if (!scope) return;
    scope.searchTerm = "";
    scope.hasResponse = false;
    scope.currentIndex = 0;
    const historyItems = document.querySelectorAll("#command-history li");
    scope.items = historyItems.length > 0 ? historyItems : undefined;
    scope.totalItems = historyItems.length;
  };
  window.panelCommandInput = (scope) => {
    commandSearchGen += 1;
    const input = scope?.$refs?.searchInputCommand || document.getElementById("search-input-command");
    if (!input || !input.value.trim()) {
      resetCommandPaletteState(scope);
    }
  };
  window.panelCommandClear = (scope) => {
    const input = scope?.$refs?.searchInputCommand || document.getElementById("search-input-command");
    if (!input || input.value === "") {
      resetCommandPaletteState(scope);
      if (scope) scope.openCommandResults = false;
      return;
    }
    input.value = "";
    resetCommandPaletteState(scope);
    // Notify HTMX's `changed` tracker so re-entering the same query after clear still searches.
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
  };
  // The search opened a second time is shown a moment after Unfold gives its box the focus, and
  // a hidden box takes none: what was typed went to the page, where «a» opens an empty form.
  // Closing it gives the keyboard back its place. Alpine's own return knows only the search box.
  // A press on another field that closed the search keeps the focus it gave.
  let commandOpener = null;
  window.panelCommandFocus = (open) => {
    const box = document.getElementById("search-input-command");
    if (open) {
      if (document.activeElement !== box) commandOpener = document.activeElement;
      const focus = (tries) => {
        if (box.getClientRects().length) box.focus();
        else if (tries) requestAnimationFrame(() => focus(tries - 1));
      };
      focus(30);
      return;
    }
    setTimeout(() => {
      const free = [document.body, null, box];
      if (free.includes(document.activeElement)) commandOpener?.focus({ preventScroll: true });
    }, 30);
  };
  // Enter with nothing marked opens the first result, when the list answers what is typed now.
  window.panelCommandFirst = (scope) => {
    const typed = scope?.$refs?.searchInputCommand?.value.trim();
    const list = document.getElementById("command-results-list");
    if (typed && scope.currentIndex === 0 && scope.items?.length && list?.dataset.term === typed) {
      scope.currentIndex = 1;
    }
  };
  const isStaleCommandResponse = (xhr) => {
    const input = document.getElementById("search-input-command");
    const current = input ? input.value.trim() : "";
    if (!current) return true;
    if (!xhr) return false;
    if (xhr._panelCommandGen !== undefined && xhr._panelCommandGen !== commandSearchGen) return true;
    if (xhr._panelCommandQuery !== undefined && xhr._panelCommandQuery !== current) return true;
    return false;
  };
  document.addEventListener("htmx:beforeRequest", (event) => {
    const elt = event.detail?.elt;
    if (!elt || elt.id !== "search-input-command") return;
    const query = elt.value.trim();
    if (!query) {
      event.preventDefault();
      return;
    }
    if (event.detail.xhr) {
      event.detail.xhr._panelCommandQuery = query;
      event.detail.xhr._panelCommandGen = commandSearchGen;
    }
  });
  document.addEventListener("htmx:beforeSwap", (event) => {
    const target = event.detail?.target;
    if (!target || (target.id !== "command-results" && target.id !== "command-results-note")) return;
    if (isStaleCommandResponse(event.detail?.xhr)) {
      event.detail.shouldSwap = false;
      event.preventDefault();
    }
  });
  // The list remembers what it answers. The browser writes it: a typed payment reference does
  // not come back in the page of someone who may not see that payment.
  document.addEventListener("htmx:afterSwap", (event) => {
    const list = document.getElementById("command-results-list");
    const query = event.detail?.xhr?._panelCommandQuery;
    if (event.detail?.target?.id === "command-results" && list && query) list.dataset.term = query;
  });
  document.addEventListener("htmx:oobBeforeSwap", (event) => {
    const target = event.detail?.target;
    if (!target || target.id !== "command-results-note") return;
    if (isStaleCommandResponse(event.detail?.xhr)) {
      event.detail.shouldSwap = false;
      event.preventDefault();
    }
  });

  // `change` too: the date picker's «امروز» sets the value without an input event.
  document.addEventListener("input", refresh);
  document.addEventListener("change", refresh);

  document.addEventListener("DOMContentLoaded", () => {
    for (const kind of PREVIEWS) {
      document.querySelectorAll(kind.selector).forEach((input) => showUnder(input, kind));
    }
    holdUnsavedWork();
    showTheOrderThatSaves();
    const tidy = () => {
      persianNumbers();
      quietIcons();
      nameFields();
    };
    // Rows, date pickers and counters keep arriving after load.
    new MutationObserver(tidy).observe(document.body, {
      childList: true,
      characterData: true,
      subtree: true,
    });
    tidy();
  });
})();
