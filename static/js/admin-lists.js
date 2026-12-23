// The lists of the panel (templates/admin/change_list.html). Everything here is a shorter way to what
// the page already does: without this file a filter is applied with its button, the search is
// emptied by hand, and the order of the categories is a field on each one's form.
(() => {
  "use strict";

  const persian = document.documentElement.lang.startsWith("fa");
  const FOCUS = "panel-list-focus";

  // --- The search and the filters ---

  // A filter left on «همه» has nothing to say in the address. The server drops it too, one
  // redirect later.
  document.addEventListener("submit", (event) => {
    if (!event.target.matches("form.list-tools[method=get]")) return;
    const blank = [...event.target.elements].filter((field) => field.name && !field.value.trim());
    for (const field of blank) field.disabled = true;
    // The page may come back from the browser's memory with its boxes as they were left.
    window.setTimeout(() => {
      for (const field of blank) field.disabled = false;
    });
  });

  // A filter applies as it is chosen. The arrow keys change a closed select one choice at a
  // time, so from the keyboard the list waits until the choosing stops, or for Enter. The new page
  // puts the keyboard back on the same filter.
  const waits = new WeakMap();
  let byKeyboard = false;
  document.addEventListener("keydown", (event) => {
    byKeyboard = true;
    const field = event.target;
    if (event.key === "Enter" && waits.has(field)) {
      event.preventDefault();
      apply(field);
    }
  }, true);
  document.addEventListener("pointerdown", () => { byKeyboard = false; }, true);

  const apply = (field) => {
    window.clearTimeout(waits.get(field));
    waits.delete(field);
    try {
      if (byKeyboard) sessionStorage.setItem(FOCUS, field.id);
    } catch { /* a browser that keeps nothing starts the next page at its top */ }
    field.form.requestSubmit();
  };
  document.addEventListener("change", (event) => {
    const field = event.target;
    if (!field.matches("form.list-tools[method=get] :is(select, input[type=checkbox])")) return;
    if (!byKeyboard) return apply(field);
    window.clearTimeout(waits.get(field));
    waits.set(field, window.setTimeout(() => apply(field), 900));
  });
  document.addEventListener("focusout", (event) => {
    if (waits.has(event.target)) apply(event.target);
  });
  document.addEventListener("DOMContentLoaded", () => {
    try {
      const id = sessionStorage.getItem(FOCUS);
      sessionStorage.removeItem(FOCUS);
      const field = id && document.getElementById(id);
      if (!field) return;
      field.closest("details")?.setAttribute("open", "");
      const fold = field.form?.querySelector("[data-list-fold]");
      if (fold && !field.getClientRects().length) unfold(fold, true);
      field.focus({ preventScroll: true });
    } catch { /* as above */ }
  });

  // A phone keeps the filters and the order behind one press (list_fold.html). Without this file
  // they stand open (no_script.html).
  const unfold = (fold, open) => {
    fold.setAttribute("aria-expanded", String(open));
    const more = fold.form.querySelector(".list-tools__more");
    if (more && open) more.open = true;
  };
  document.addEventListener("click", (event) => {
    const fold = event.target.closest?.("[data-list-fold]");
    if (fold) unfold(fold, fold.getAttribute("aria-expanded") !== "true");
  });

  // The way to empty the search, inside its box. The orders' own search (admin-experience.js)
  // answers as it is typed and brings its own.
  document.addEventListener("DOMContentLoaded", () => {
    if (document.body.matches(".model-order")) return;
    for (const box of document.querySelectorAll("form.list-tools[method=get] .list-tools__box")) {
      const input = box.querySelector("input[type=search]");
      if (!input) continue;
      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "list-search-clear";
      clear.setAttribute("aria-label", persian ? "پاک کردن جستجو" : "Clear search");
      clear.innerHTML = '<span class="material-symbols-outlined" aria-hidden="true">close</span>';
      const sync = () => { clear.hidden = !input.value; };
      input.addEventListener("input", sync);
      clear.addEventListener("click", () => {
        const searched = input.defaultValue.trim();
        input.value = "";
        sync();
        if (searched) input.form.requestSubmit();
        else input.focus();
      });
      sync();
      box.append(clear);
    }
  });

  // --- The order of the rows ---

  // Dragging a row, or moving it with the arrow keys, changes nothing until it is saved. The bar
  // under the list says so and stays in view.
  const unsaved = () => {
    const bar = document.querySelector("[data-order-bar]");
    if (!bar) return;
    bar.dataset.unsaved = "";
    for (const part of bar.querySelectorAll("[data-order-unsaved]")) part.hidden = false;
  };
  document.addEventListener("end", (event) => {
    if (event.target.id === "result_list") unsaved();
  });
  document.addEventListener("keydown", (event) => {
    const handle = event.target.closest?.("[data-move-row]");
    if (!handle || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    const row = handle.closest("tbody");
    const up = event.key === "ArrowUp";
    const beside = up ? row.previousElementSibling : row.nextElementSibling;
    if (!beside?.matches("tbody")) return;
    if (up) beside.before(row);
    else beside.after(row);
    const table = row.closest("table");
    window.sortRecords({ from: table });
    handle.focus();
    unsaved();
    const place = document.querySelector("[data-row-place]");
    if (!place) return;
    const rows = [...table.tBodies];
    const digits = (number) => number.toLocaleString(persian ? "fa-IR" : "en");
    place.textContent = place.dataset.rowPlace
      .replace("{n}", digits(rows.indexOf(row) + 1))
      .replace("{all}", digits(rows.length));
  });
})();
