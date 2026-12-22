// The catalogue's forms and lists. A link to a field opens the section it is folded in and puts the
// keyboard in it. Without this file the same links still scroll there, and the browser opens
// the section itself.
(() => {
  "use strict";

  const FIELDS = "input:not([type=hidden]),select,textarea";

  // Django names a split date by its two boxes, `id_promo_ends_at_0`, and the field itself
  // by nothing on the page.
  const find = (id) => document.getElementById(id) || document.getElementById(`${id}_0`);

  const show = (id) => {
    const target = find(id);
    if (!target) return false;
    for (let part = target; part; part = part.parentElement) {
      if (part.matches("details")) part.open = true;
    }
    // A section's own <details> is inside it, not around it.
    if (target.matches(".form-section")) {
      const folded = target.querySelector(":scope > details");
      if (folded) folded.open = true;
    }
    if (target.matches(FIELDS)) {
      target.focus({ preventScroll: true });
      (target.closest(".field-line") || target).scrollIntoView({ block: "center" });
    } else {
      const heading = target.querySelector("h2") || target;
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      target.scrollIntoView({ block: "start" });
    }
    return true;
  };

  document.addEventListener("click", (event) => {
    const link = event.target.closest('.form-guide a[href^="#"]');
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    const id = decodeURIComponent(link.hash.slice(1));
    if (!show(id)) return;
    event.preventDefault();
    window.history.replaceState(null, "", `#${id}`);
  });

  // A filter left on «همه» has nothing to say in the address. The server drops it too, one
  // redirect later.
  document.addEventListener("submit", (event) => {
    if (!event.target.matches(".list-tools")) return;
    const blank = [...event.target.elements].filter((field) => field.name && !field.value.trim());
    for (const field of blank) field.disabled = true;
    // The page may come back from the browser's memory with its boxes as they were left.
    window.setTimeout(() => {
      for (const field of blank) field.disabled = false;
    });
  });

  // The way back from choosing a supplier ends at the plan it was chosen for.
  document.addEventListener("DOMContentLoaded", () => {
    if (window.location.hash.length > 1) show(decodeURIComponent(window.location.hash.slice(1)));
  });
})();
