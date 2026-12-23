# ADR-0034 — The panel is organised by task, with one answer for each fact

**Status:** Accepted · 2026-12-22

**Context.** The panel had grown one page at a time. Linking a supplier's offer to a plan meant leaving the list, losing its filters and finding the way back. The lists had five designs of search and filter. The same link could be ready on one page and unconfirmed on another, and three pages counted outdated supplier lists differently. Date boxes read only the Gregorian calendar, so a Jalali year was saved as the year 784. A product page left open since the morning wrote the morning's price back over a newer one.

**Decision.**

- The menu has five groups that follow the work: daily work, the shop, supply and price, shopfront and settings, reports and messages. Home starts with the work that waits and holds one filled button.
- Work happens where the need appears. An offer's row opens in place, suggests the plans that fit, links one, compares it and asks for approval. The list keeps its filters, page and position. Starting from a plan shows the offers for that plan with the profit of each, then the next plan without a supplier.
- Every list uses `core.admin_lists`: labelled search and filters, removable chips, one count, one pager.
- One function answers each fact: `supplier_watch.link_state` for a link, `supplier_watch.list_status` for the age of a supplier's list. Only the price approval keeps its stricter 45-minute limit.
- `core.panel_dates` reads and shows Jalali dates and still understands a Gregorian year.
- `core.form_snapshot` signs the values a form was opened with. A box nobody touched keeps the newer value, and a real conflict is asked about under its own field.
- Pages are open sections with a heading and a hairline. Borders belong to tables, notices and forms that open in place. The shared parts are `.panel-fold`, `.panel-section`, `.panel-back` and `.panel-bar` in `admin-experience.css`.

**Amendment — 2026-12-23: what the first day of use showed.** The two background programs were off, and the panel only showed a refresh that never moved. Each program now leaves a trace in the cache (`core.workers`). A page that waits for one says that it is off, what that stops, and where to start it. The offers are divided by product again, with a board of every product and its count, because a list of thousands of offers could be searched but not looked through. A page opened from another one names the place it leads back to (`way_back` in `core.templatetags.panel_way`); the header's arrow did not. Tables follow the room beside the menu through container queries, not the width of the window.

**Amendment — 2026-12-23: parts that can be told apart, and a guide.** The menu, the header and the content had one colour, so a long page read as one list and no page said what it was for. The content now has a ground of its own (`--panel-ground`). A heading stands on it, and what belongs to the heading stands on a surface below it (`.panel-box`), never a box in a box; this replaces the heading with a hairline. Beside the product form the list of steps marks the part on the screen. Each page of the menu says under its name what is done there, and the guide (`/admin/guide/`, linked from every header) holds those sentences with the main jobs step by step and the panel's words. The sentences are kept with the menu (`about` in `UNFOLD["SIDEBAR"]`) and the jobs in `dashboard.panel_jobs`, which the first page and the search read too, so the three cannot disagree. A new page of the menu needs its sentence.

**Alternatives.** *A separate front end for the supply pages:* smoother, but a second stack to keep and a page that fails without JavaScript. *Django's stock lists and forms with a new theme:* cheaper, and the journeys between sections would have stayed. *A version number on each row instead of a snapshot:* it refuses every older form, also one that changed something else.

**Consequences.** Every page can be read, and what its boxes hold can be saved, without JavaScript. The scripts mostly spare the reload; adding a row under a product, dragging rows into order and previewing unsaved changes need them. More of Unfold's templates are overridden, so an upgrade of Unfold needs a look at `templates/unfold/`. A new panel page has to use the shared list bar, state functions and date boxes, or it will disagree with the others.

**Revisit when** a second person works in the panel and needs a different menu, or when Unfold changes the templates overridden here.
