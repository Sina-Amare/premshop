// The catalogue's forms. A link to a field opens the section it is folded in and puts the
// keyboard in it. Without this file the same links still scroll there, and the browser opens
// the section itself.
(() => {
  "use strict";

  const FIELDS = "input:not([type=hidden]),select,textarea";

  // Django names a split date by its two boxes, `id_promo_ends_at_0`, and the field itself
  // by nothing on the page.
  const find = (id) => document.getElementById(id) || document.getElementById(`${id}_0`);

  const show = (target) => {
    if (!target) return false;
    for (let part = target; part; part = part.parentElement) {
      if (part.matches("details")) part.open = true;
    }
    // The <details> of a section, or of a row of one, is inside it and not around it.
    const folded = target.querySelector(":scope > details, :scope > .row-card > .row-card__fold");
    if (folded) folded.open = true;
    if (target.matches(FIELDS)) {
      target.focus({ preventScroll: true });
      (target.closest(".field-line") || target).scrollIntoView({ block: "center" });
    } else {
      const heading = target.querySelector("h2, h3, summary") || target;
      if (!heading.matches("summary")) heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
      target.scrollIntoView({ block: "start" });
    }
    return true;
  };

  document.addEventListener("click", (event) => {
    const link = event.target.closest(':is(.form-guide, .form-refusals) a[href^="#"]');
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    const id = decodeURIComponent(link.hash.slice(1));
    if (!show(find(id))) return;
    event.preventDefault();
    window.history.replaceState(null, "", `#${id}`);
  });

  // The way back from choosing a supplier ends at the plan it was chosen for.
  document.addEventListener("DOMContentLoaded", () => {
    if (window.location.hash.length > 1) {
      show(find(decodeURIComponent(window.location.hash.slice(1))));
    }
  });

  // The form is many screens long: the list beside it marks the step of the part on the screen.
  document.addEventListener("DOMContentLoaded", () => {
    const names = document.querySelectorAll(".form-guide__name");
    const steps = new Map();
    for (const link of names) {
      const target = find(decodeURIComponent(link.hash.slice(1)));
      const part = target?.closest(".form-section") || target;
      if (part && !steps.has(part)) steps.set(part, link);
    }
    if (steps.size < 2) return;
    const parts = [...steps.keys()];
    // Two steps can share a part, and a low part cannot come up to the line: the step that was
    // pressed keeps the mark until the reader moves on.
    let pressed = null;
    const mark = () => {
      const line = window.innerHeight * 0.4;
      // At the end of the page the last part cannot come any higher.
      const atEnd = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2;
      const here = parts.findLast((part) => atEnd || part.getBoundingClientRect().top <= line);
      const current = pressed || steps.get(here || parts[0]);
      if (current.hasAttribute("aria-current")) return;
      for (const link of names) link.removeAttribute("aria-current");
      current.setAttribute("aria-current", "true");
      // On a low window the list has a scroll of its own; scrollIntoView would move the page too.
      const list = current.closest(".form-guide");
      list.scrollTop = current.offsetTop - list.clientHeight / 2;
    };
    for (const kind of ["wheel", "touchmove", "keydown", "pointerdown"]) {
      window.addEventListener(kind, () => (pressed = null), { passive: true });
    }
    for (const link of names) {
      link.addEventListener("click", () => {
        pressed = link;
        mark();
      });
    }
    let waiting = false;
    window.addEventListener(
      "scroll",
      () => {
        if (waiting) return;
        waiting = true;
        window.requestAnimationFrame(() => {
          waiting = false;
          mark();
        });
      },
      { passive: true },
    );
    mark();
  });

  // The browser brings the caret of a textarea into view, not the box: Tab left the lower half
  // of one under the save bar.
  document.addEventListener("keyup", (event) => {
    if (event.key === "Tab" && event.target.matches?.("textarea")) {
      event.target.scrollIntoView({ block: "nearest", behavior: "instant" });
    }
  });

  // «Save and continue» loads the form again, eight thousand pixels of it on a phone. It opens
  // at the plan or the section that was being worked on, with the message there.
  const ROW = ".form-group:not(.empty-form)";
  const PARTS = `${ROW}, .form-section`;
  const RETURN_KEY = `panel-return:${window.location.pathname}`;
  // A form that never arrived must not move a visit made later.
  const RETURN_FOR_MS = 60000;
  let lastField = null;

  const inView = (node) => {
    const place = node.getBoundingClientRect();
    return place.bottom > 0 && place.top < window.innerHeight;
  };

  const workedOn = (form) => {
    if (lastField && inView(lastField)) return lastField.closest(PARTS);
    const inside = [...form.querySelectorAll(PARTS)].filter((part) => {
      const place = part.getBoundingClientRect();
      return place.height && place.top < window.innerHeight / 2 && place.bottom > window.innerHeight / 2;
    });
    // The last one is the innermost: a plan inside the section of plans.
    return inside.at(-1);
  };

  // A row is known by its record: a deleted or moved neighbour changes its number.
  const RECORD = 'input[type="hidden"][name$="-id"]';

  document.addEventListener("focusin", (event) => {
    if (event.target.matches(FIELDS)) lastField = event.target;
  });

  document.addEventListener("submit", (event) => {
    if (event.submitter?.name !== "_continue") return;
    const part = workedOn(event.target);
    if (!part) return;
    const record = part.matches(ROW) ? part.querySelector(RECORD) : null;
    const place = {
      at: Date.now(),
      // A section the steps do not link to is known by its heading.
      id: part.id || part.closest(".form-section")?.id || part.getAttribute("aria-labelledby") || "",
      group: record?.name.replace(/\d+-id$/, "") || "",
      record: record?.value || "",
      row: record?.name || "",
    };
    window.sessionStorage.setItem(RETURN_KEY, JSON.stringify(place));
  });

  document.addEventListener("DOMContentLoaded", () => {
    const kept = window.sessionStorage.getItem(RETURN_KEY);
    window.sessionStorage.removeItem(RETURN_KEY);
    // A refused save stays at the top, where the list of what to put right is.
    if (!kept || document.querySelector(".errornote")) return;
    const place = JSON.parse(kept);
    if (Date.now() - place.at > RETURN_FOR_MS) return;
    const rows = [...document.querySelectorAll(`${ROW} ${RECORD}`)];
    const row = place.record
      ? rows.find((input) => input.name.startsWith(place.group) && input.value === place.record)
      : rows.find((input) => place.row && input.name === place.row);
    const part = row?.closest(ROW) || find(place.id)?.closest(PARTS);
    if (!part || part === document.querySelector(".form-section")) return;
    show(part);
    window.panelMessagesAt?.(part);
  });
})();
