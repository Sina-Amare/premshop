// The panel's date boxes (apps/core/panel_dates.py): the day in words under each, and a Jalali
// calendar and a short list of times beside them. Everything works by typing without it, and
// the server reads the text again, so nothing here decides what a date means on its own.
(() => {
  "use strict";

  const DAY = 86400000;
  const DATE = "input[data-panel-date]";
  const TIME = "input[data-panel-time]";
  const root = document.documentElement;
  const persian = () => root.lang.startsWith("fa");
  const words = (fa, en) => (persian() ? fa : en);

  const DIGITS = "۰۱۲۳۴۵۶۷۸۹";
  const toLatin = (text) =>
    String(text)
      .replace(/[۰-۹]/g, (d) => String(DIGITS.indexOf(d)))
      .replace(/[٠-٩]/g, (d) => String(d.charCodeAt(0) - 0x0660));
  const shown = (text) =>
    persian() ? String(text).replace(/[0-9]/g, (d) => DIGITS[Number(d)]) : String(text);
  const two = (number) => String(number).padStart(2, "0");

  // apps.core.formatting.JALALI_MONTHS and JALALI_MONTHS_EN.
  const MONTHS = [
    ["فروردین", "Farvardin"], ["اردیبهشت", "Ordibehesht"], ["خرداد", "Khordad"], ["تیر", "Tir"],
    ["مرداد", "Mordad"], ["شهریور", "Shahrivar"], ["مهر", "Mehr"], ["آبان", "Aban"],
    ["آذر", "Azar"], ["دی", "Dey"], ["بهمن", "Bahman"], ["اسفند", "Esfand"],
  ];
  const WEEK = [
    ["شنبه", "Saturday", "ش", "Sa"], ["یکشنبه", "Sunday", "ی", "Su"],
    ["دوشنبه", "Monday", "د", "Mo"], ["سه‌شنبه", "Tuesday", "س", "Tu"],
    ["چهارشنبه", "Wednesday", "چ", "We"], ["پنجشنبه", "Thursday", "پ", "Th"],
    ["جمعه", "Friday", "ج", "Fr"],
  ];
  const monthName = (month) => words(...MONTHS[month - 1]);
  const weekday = (time) => (new Date(time).getUTCDay() + 1) % 7;

  // The browser knows the Jalali calendar in one direction: it names the Jalali day of a moment.
  const CALENDAR = new Intl.DateTimeFormat("en-US-u-ca-persian-nu-latn", {
    year: "numeric", month: "numeric", day: "numeric", timeZone: "UTC",
  });
  const jalaliOf = (time) => {
    const parts = {};
    for (const part of CALENDAR.formatToParts(new Date(time))) parts[part.type] = Number(part.value);
    return { year: parts.year, month: parts.month, day: parts.day };
  };
  // The other direction counts from the first day of spring, which falls on 19 to 22 March, and
  // takes the neighbour that reads back as the same day. None does for 30 Esfand of most years.
  const timeOf = (year, month, day) => {
    if (month < 1 || month > 12 || day < 1 || day > 31) return null;
    const passed = month <= 7 ? (month - 1) * 31 : 186 + (month - 7) * 30;
    const about = Date.UTC(year + 621, 2, 20 + passed + day);
    for (const step of [0, 1, -1, 2, -2]) {
      const time = about + step * DAY;
      const found = jalaliOf(time);
      if (found.year === year && found.month === month && found.day === day) return time;
    }
    return null;
  };
  const daysIn = (year, month) => (month < 7 ? 31 : timeOf(year, month, 30) === null ? 29 : 30);

  // What parse_panel_date reads: a year from 1300 to 1499 is Jalali, 1900 to 2199 Gregorian.
  const read = (text) => {
    // Without what a paste brings along, as the server reads it.
    const plain = toLatin(text).replace(/[\s\u200c-\u200f\u202a-\u202e\u2066-\u2069]+/g, "");
    const found = plain.match(/^([0-9]{4})([/.-])([0-9]{1,2})\2([0-9]{1,2})$/);
    if (!found) return null;
    const [year, month, day] = [found[1], found[3], found[4]].map(Number);
    if (year >= 1300 && year < 1500) return timeOf(year, month, day);
    if (year < 1900 || year >= 2200) return null;
    const date = new Date(Date.UTC(year, month - 1, day));
    return date.getUTCMonth() === month - 1 && date.getUTCDate() === day ? date.getTime() : null;
  };
  const spoken = (time) => {
    const { year, month, day } = jalaliOf(time);
    return `${shown(day)} ${monthName(month)} ${shown(year)}`;
  };

  // The day under the box, as the panel prints dates.
  const echo = (input) => {
    if (input.name.includes("__prefix__")) return;
    let line = input.parentElement.querySelector(":scope > .date-preview");
    if (!line) {
      line = document.createElement("div");
      line.className = "date-preview";
      input.parentElement.append(line);
    }
    const time = read(input.value);
    line.textContent = time === null ? "" : spoken(time);
    line.hidden = time === null;
  };

  const fill = (input, value) => {
    input.value = value;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  };

  // The shop's clock, whatever the clock of this device is set to.
  const now = () => {
    const parts = {};
    const format = new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Tehran", hourCycle: "h23",
      year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
    for (const part of format.formatToParts(new Date())) parts[part.type] = part.value;
    return {
      today: Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day)),
      clock: `${parts.hour}:${parts.minute}`,
    };
  };

  /* The panel that opens at a box: one element, drawn again for each box. */

  let panel = null;
  let opener = null;
  let input = null;
  let view = null;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const button = (className, text, act) => {
    const node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", act);
    return node;
  };

  const close = ({ refocus = true } = {}) => {
    if (!opener) return;
    panel.hidden = true;
    opener.setAttribute("aria-expanded", "false");
    if (refocus) opener.focus({ preventScroll: true });
    opener = null;
  };

  const place = () => {
    if (!opener) return;
    const box = input.getBoundingClientRect();
    const { offsetWidth: wide, offsetHeight: high } = panel;
    const left = root.dir === "rtl" ? box.right - wide : box.left;
    const below = box.bottom + 4 + high <= window.innerHeight || box.top < high + 4;
    panel.style.left = `${Math.max(8, Math.min(left, root.clientWidth - wide - 8))}px`;
    panel.style.top = `${below ? box.bottom + 4 : box.top - high - 4}px`;
  };

  const pickDay = (time) => {
    const { year, month, day } = jalaliOf(time);
    fill(input, `${year}/${two(month)}/${two(day)}`);
    close();
  };

  const turn = (months) => {
    const count = view.year * 12 + view.month - 1 + months;
    view = { year: Math.floor(count / 12), month: (count % 12) + 1 };
  };

  // Drawn again for each month; the day in `focus` is the one the arrow keys start from.
  const drawDays = (focus, { move = true } = {}) => {
    const { today } = now();
    const chosen = read(input.value);
    const head = el("div", "date-panel__head");
    const title = el("p", "date-panel__title", `${monthName(view.month)} ${shown(view.year)}`);
    title.setAttribute("aria-live", "polite");
    const step = (months, name) =>
      button("date-panel__step", name, () => {
        turn(months);
        drawDays(timeOf(view.year, view.month, 1), { move: false });
        panel.querySelectorAll(".date-panel__step")[months < 0 ? 0 : 1].focus();
      });
    head.append(
      step(-1, words("ماه قبل", "Previous")),
      title,
      step(1, words("ماه بعد", "Next")),
    );

    const table = el("table", "date-panel__days");
    const names = el("tr");
    for (const [fa, en, short, shortEn] of WEEK) {
      const cell = el("th", "", words(short, shortEn));
      cell.scope = "col";
      cell.setAttribute("aria-label", words(fa, en));
      names.append(cell);
    }
    table.append(el("thead"), el("tbody"));
    table.tHead.append(names);
    const first = timeOf(view.year, view.month, 1);
    let row = null;
    for (let day = 1 - weekday(first); day <= daysIn(view.year, view.month); day += 1) {
      if (!row || row.cells.length === 7) table.tBodies[0].append((row = el("tr")));
      const cell = el("td");
      row.append(cell);
      if (day < 1) continue;
      const time = first + (day - 1) * DAY;
      const pick = button("date-panel__day", shown(day), () => pickDay(time));
      pick.dataset.time = time;
      pick.tabIndex = time === focus ? 0 : -1;
      pick.setAttribute("aria-label", `${words(...WEEK[weekday(time)])} ${spoken(time)}`);
      if (time === today) pick.setAttribute("aria-current", "date");
      if (time === chosen) pick.setAttribute("aria-pressed", "true");
      cell.append(pick);
    }

    const foot = el("div", "date-panel__foot");
    foot.append(button("date-panel__act", words("امروز", "Today"), () => pickDay(today)));
    if (input.value.trim()) {
      foot.append(
        button("date-panel__act", words("پاک کردن", "Clear"), () => {
          const clock = input.closest(".datetime")?.querySelector(TIME);
          if (clock) fill(clock, "");
          fill(input, "");
          close();
        }),
      );
    }
    panel.replaceChildren(head, table, foot);
    if (move) panel.querySelector('.date-panel__day[tabindex="0"]').focus({ preventScroll: true });
    place();
  };

  const showDay = (time) => {
    view = jalaliOf(time);
    drawDays(time);
  };

  const drawTimes = () => {
    const list = el("div", "date-panel__times");
    const times = [
      ["00:00", words("شروع روز", "Start of the day")],
      ["06:00", words("صبح", "Morning")],
      ["12:00", words("ظهر", "Noon")],
      ["18:00", words("عصر", "Evening")],
      ["23:59", words("پایان روز", "End of the day")],
      [now().clock, words("اکنون", "Now")],
    ];
    for (const [value, name] of times) {
      const pick = button("date-panel__time", "", () => {
        fill(input, value);
        close();
      });
      pick.append(el("span", "", shown(value)), el("span", "date-panel__time-name", name));
      if (toLatin(input.value).trim() === value) pick.setAttribute("aria-pressed", "true");
      list.append(pick);
    }
    panel.replaceChildren(list);
    (list.querySelector("[aria-pressed]") || list.firstChild).focus({ preventScroll: true });
    place();
  };

  const open = (trigger) => {
    if (!panel) {
      panel = el("div", "date-panel");
      panel.setAttribute("role", "dialog");
      document.body.append(panel);
      panel.addEventListener("keydown", onKey);
    }
    if (opener) close({ refocus: false });
    opener = trigger;
    input = trigger.parentElement.querySelector("input");
    trigger.setAttribute("aria-expanded", "true");
    panel.setAttribute(
      "aria-label",
      input.getAttribute("aria-label") || trigger.textContent.trim(),
    );
    panel.hidden = false;
    if (input.matches(DATE)) showDay(read(input.value) ?? now().today);
    else drawTimes();
  };

  const onKey = (event) => {
    const day = event.target.closest(".date-panel__day");
    const time = event.target.closest(".date-panel__time");
    if (time && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      const next = event.key === "ArrowDown" ? time.nextElementSibling : time.previousElementSibling;
      if (next) next.focus();
      event.preventDefault();
    }
    if (!day) return;
    const at = Number(day.dataset.time);
    const forward = root.dir === "rtl" ? "ArrowLeft" : "ArrowRight";
    const back = root.dir === "rtl" ? "ArrowRight" : "ArrowLeft";
    const steps = {
      [forward]: 1, [back]: -1, ArrowDown: 7, ArrowUp: -7,
      Home: -weekday(at), End: 6 - weekday(at),
    };
    if (event.key in steps) {
      showDay(at + steps[event.key] * DAY);
    } else if (event.key === "PageUp" || event.key === "PageDown") {
      const { year, month, day: number } = jalaliOf(at);
      view = { year, month };
      turn(event.key === "PageUp" ? -1 : 1);
      showDay(timeOf(view.year, view.month, Math.min(number, daysIn(view.year, view.month))));
    } else {
      return;
    }
    event.preventDefault();
  };

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest?.("[data-box-open]");
    if (!trigger) return;
    if (trigger === opener) close();
    else open(trigger);
  });
  document.addEventListener("pointerdown", (event) => {
    if (opener && !panel.contains(event.target) && !opener.contains(event.target)) {
      close({ refocus: false });
    }
  });
  // Tab past the last button leaves the panel, which then has nothing more to say.
  document.addEventListener("focusin", (event) => {
    if (opener && !panel.contains(event.target) && event.target !== opener) {
      close({ refocus: false });
    }
  });
  // Before anything else hears it: Escape here means the calendar, not the row it stands in.
  document.addEventListener(
    "keydown",
    (event) => {
      if (event.key !== "Escape" || !opener) return;
      event.stopPropagation();
      event.preventDefault();
      close();
    },
    true,
  );
  window.addEventListener("scroll", place, true);
  window.addEventListener("resize", place);

  // A day brings the hour that is meant most often with it: a period starts at the first minute of
  // its day and ends at the last. A day taken back takes that hour along. The server does the same
  // for a day sent alone.
  const edgeOf = (clock) => (clock.hasAttribute("data-day-end") ? "23:59" : "00:00");
  document.addEventListener("change", ({ target }) => {
    const clock = target.matches?.(DATE) && target.closest(".datetime")?.querySelector(TIME);
    if (!clock) return;
    if (read(target.value) !== null && !clock.value.trim()) fill(clock, edgeOf(clock));
    else if (!target.value.trim() && clock.value === edgeOf(clock)) fill(clock, "");
  });
  // A click in that hour selects it whole, so the one that is typed replaces it.
  document.addEventListener("click", ({ target }) => {
    if (!target.matches?.(TIME) || target.value !== edgeOf(target)) return;
    if (target.selectionStart === target.selectionEnd) target.select();
  });

  // Digits typed on a Persian keyboard become the ones the boxes are written in, one for one,
  // so the caret stays where it was. `change` too: a box the calendar fills gets both.
  const follow = ({ target }) => {
    if (!target.matches?.(`${DATE},${TIME}`)) return;
    const latin = toLatin(target.value);
    if (latin !== target.value) {
      const caret = target.selectionStart;
      target.value = latin;
      target.setSelectionRange(caret, caret);
    }
    if (target.matches(DATE)) echo(target);
  };
  document.addEventListener("input", follow);
  document.addEventListener("change", follow);

  root.dataset.panelDates = "";
  document.querySelectorAll(DATE).forEach(echo);
})();
