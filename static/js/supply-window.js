// A plan's suppliers, over the product's form. Every link and form here is the plan's own page
// (supplier_watch_plan), so all of it works without this script; with it the page opens in a
// window, and what is half written in the product's form stays where it is.
(() => {
  "use strict";

  const FRAGMENT = "X-Panel-Fragment";
  const BACK_AT = "supply-window-plan";
  const win = document.getElementById("supply-window");
  const actions = document.getElementById("supply-actions");
  if (!win || !actions) return;
  const body = win.querySelector("[data-supply-body]");
  const said = win.querySelector("[data-supply-messages]");
  const form = document.querySelector("form.warn-unsaved-form");

  // A form that came back refused holds what was typed, and none of it is saved.
  let edited = Boolean(form?.querySelector(".errornote") || form?.hasAttribute("data-holds-typed"));
  for (const name of ["input", "change"]) form?.addEventListener(name, () => { edited = true; });

  const boxOf = (plan) => document.querySelector(`[data-supply-of="${CSS.escape(plan)}"]`);
  const unfold = (node) => {
    for (let part = node; part; part = part.parentElement) {
      if (part.matches("details")) part.open = true;
    }
  };

  // The form was loaded again after a change: the plan it was about is open and in sight.
  let last = null;
  try {
    last = sessionStorage.getItem(BACK_AT);
    sessionStorage.removeItem(BACK_AT);
  } catch { /* Storage is off: the page opens at the plans. */ }
  const lastBox = last && boxOf(last);
  if (lastBox) {
    unfold(lastBox);
    requestAnimationFrame(() => lastBox.scrollIntoView({ block: "center" }));
  }
  const comeBackTo = (plan) => {
    try { sessionStorage.setItem(BACK_AT, plan); } catch { /* As above. */ }
  };

  const isTyped = (field) => {
    if (field.type === "hidden" || field.type === "search") return false;
    if (field.type === "checkbox" || field.type === "radio") return field.checked !== field.defaultChecked;
    if (field.tagName !== "SELECT") return field.value !== field.defaultValue;
    const first = [...field.options].find((option) => option.defaultSelected) || field.options[0];
    return field.value !== first?.value;
  };
  // Whether something typed in the window would go, other than what is being sent.
  const wouldLose = (sent = null) =>
    [...body.querySelectorAll("input, select, textarea")].some((field) => field.form !== sent && isTyped(field)) ||
    [...body.querySelectorAll("[data-focus-on-load]")].some((error) => error.closest("form") !== sent);
  const mayGoOn = (sent) => !wouldLose(sent) || window.confirm(win.dataset.unsaved);

  let turn = 0;
  let changed = false;
  let openPlan = null;
  let planPage = "";

  const say = (nodes) => {
    said.replaceChildren(...nodes);
    said.hidden = !nodes.length;
  };
  const sayFailed = () => {
    const text = document.createElement("p");
    text.className = "supply-window__failed";
    text.textContent = win.dataset.failed;
    say([text]);
    said.focus({ preventScroll: true });
  };

  const show = (page, cardId) => {
    const box = page.querySelector("template[data-supply-box]");
    openPlan = box.dataset.supplyBox;
    planPage = box.dataset.page;
    boxOf(openPlan)?.replaceChildren(box.content);
    say([...(page.querySelector("[data-supply-said]")?.children || [])]);
    const at = body.scrollTop;
    body.replaceChildren(page.querySelector(".plan-page"));
    for (const link of body.querySelectorAll("a[href]")) {
      if (link.pathname === window.location.pathname || staysHere(link)) continue;
      link.target = "_blank";
      link.rel = "noopener";
    }
    const card = body.querySelector(".watch-link-card--just-linked") || (cardId && document.getElementById(cardId));
    if (card && body.contains(card)) {
      const terms = card.querySelector(".link-terms");
      if (terms) terms.open = true;
    }
    const error = body.querySelector("[data-focus-on-load]");
    const search = body.querySelector("#plan-find-q");
    if (error) {
      error.focus();
    } else if (card && body.contains(card)) {
      card.scrollIntoView({ block: "start" });
      card.tabIndex = -1;
      card.focus({ preventScroll: true });
    } else {
      body.scrollTop = at;
      (search || said).focus({ preventScroll: true });
    }
  };

  // An error page or the sign-in page is not the plan, and never lands in the window.
  const load = async (url, options = {}, cardId = "") => {
    const mine = ++turn;
    win.setAttribute("aria-busy", "true");
    if (!win.open) {
      body.replaceChildren();
      say([]);
      win.showModal();
    }
    try {
      const answer = await fetch(url, {
        credentials: "same-origin", ...options, headers: { [FRAGMENT]: "1" },
      });
      if (answer.headers.get(FRAGMENT) !== "1") throw new Error("not a fragment");
      const page = new DOMParser().parseFromString(await answer.text(), "text/html");
      if (options.method === "POST" && answer.ok) changed = true;
      if (mine === turn && win.open) show(page, cardId);
    } catch {
      if (mine === turn && win.open) sayFailed();
    } finally {
      if (mine === turn) win.removeAttribute("aria-busy");
    }
  };

  const staysHere = (link) => /\/suppliers\/watch\/plan\/\d+\/$/.test(link.pathname);
  const plain = (event) => event.button === 0 && !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey);

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-supply-open]");
    if (!link || !plain(event)) return;
    event.preventDefault();
    changed = false;
    load(link.dataset.supplyOpen || link.href, {}, link.hash.slice(1));
  });

  body.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || !plain(event) || link.target === "_blank") return;
    event.preventDefault();
    const inside = link.hash && body.querySelector(`[id="${CSS.escape(link.hash.slice(1))}"]`);
    if (inside) {
      const terms = inside.querySelector(".plan-supplier__foot details, .link-terms");
      if (terms) terms.open = true;
      unfold(inside);
      inside.scrollIntoView({ block: "start" });
    } else if (staysHere(link)) {
      if (mayGoOn(null)) load(link.href, {}, link.hash.slice(1));
    } else {
      // A step that only the plan's own page has, as the dollar rate.
      window.open(`${planPage}${link.hash}`, "_blank", "noopener");
    }
  });

  body.addEventListener("submit", (event) => {
    const sent = event.target;
    event.preventDefault();
    if (win.getAttribute("aria-busy") === "true" || !mayGoOn(sent)) return;
    const data = new FormData(sent, event.submitter);
    if (sent.method === "get") {
      load(`${sent.action}?${new URLSearchParams(data)}`);
      return;
    }
    const card = sent.closest(".plan-supplier");
    load(sent.action, { method: "POST", body: data }, card ? card.id : "");
  });

  // The buttons in the form's own box. With nothing half written the form is simply loaded
  // again, with its prices as they are now; else the answer opens in the window.
  actions.addEventListener("submit", (event) => {
    const button = event.submitter;
    const plan = button?.closest("[data-supply-of]")?.dataset.supplyOf;
    if (!button || !plan) return;
    if (!edited) {
      comeBackTo(plan);
      return;
    }
    event.preventDefault();
    if (win.getAttribute("aria-busy") === "true") return;
    const data = new FormData(actions, button);
    data.delete("from_form");
    load(button.formAction, { method: "POST", body: data });
  });

  const close = () => {
    if (!mayGoOn(null)) return;
    win.close();
  };
  win.querySelector("[data-supply-close]").addEventListener("click", close);
  win.addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
  win.addEventListener("click", (event) => {
    if (event.target === win) close();
  });
  win.addEventListener("close", () => {
    turn += 1;
    win.removeAttribute("aria-busy");
    // The prices in the form may be other ones now. What is typed in it is worth more than that:
    // then it stays, and saving it keeps the newer price (apps/core/form_snapshot.py).
    if (changed && !edited && openPlan) {
      comeBackTo(openPlan);
      window.location.reload();
      return;
    }
    if (openPlan) boxOf(openPlan)?.querySelector("a[data-supply-open]")?.focus();
  });
})();
