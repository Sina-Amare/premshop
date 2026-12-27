# ADR-0041 — The catalogue filled from outside, with a key that ends

**Status:** Accepted · 2026-12-27

**Context.** Pages, pictures and films of products are made on another machine, which has neither the panel nor a way into the server. Typing each into the panel's form is slow, and a copy of a whole database would carry far more than the catalogue.

**Decision.** One address of the shop, `/catalogue/`, reads the catalogue and saves drafts for whoever sends its key in `Authorization: Bearer`. The code is `apps/catalog/transfer.py`.

*The key.*

- `manage.py catalogue_key` prints a new one, once. It lives 14 days, or `--days` up to 30. `--off` ends it at once, and a new key ends the one before.
- The database keeps only a keyed hash of it, with its end.
- Without the right key the address answers like any unknown page, and nothing sent is read.

*What it opens.*

- `GET /catalogue/` gives the categories, the products and the suppliers' active offers.
- `POST /catalogue/` adds categories, and changes those with no published product.
- `POST /catalogue/<slug>/` takes one picture or film, or the page of a new product or a draft: texts, sections, specifications, questions and plans. A refusal says why and leaves the shop as it was.

*What customers know, it cannot change.*

- A published product, a sold-out one, one that somebody has ordered, and the categories on the site are refused. The operator changes them in the panel.
- It publishes, hides and deletes no product, plan or category.
- What it saved is published only from the product's own page in the panel, opened after the last save from outside. An older page and the list's action are refused, and until then none of its plans moves to another product and its sections are not offered for copying. `Product.outside_saved_at` holds that moment until the page is saved.
- The cost of a plan with a supplier stays the supplier's (ADR-0035).
- A field that is not in its list is refused. Customers, orders, payments, settings and the suppliers' keys are in none.

*Two people at once.* What it reads of a product or a category carries a mark of that version, and a save must name it, so a change made in the panel since is not written over. A row that keeps its title or question is changed in place: what somebody types into it on an open page stays.

*Files.* Pictures are drawn again as in the panel. A film is an MP4 of 12 MB at most. Each comes alone, named by its content, so one sent twice is stored once. nginx takes 13 MB there and four requests at a time from one address.

**Alternatives.** *An account for the panel:* it needs a person's second sign-in step, and its form is made for a browser. *A key in the environment file:* it has no end of its own, and taking it back needs a restart. *The key in Redis:* it saves to the disk only now and then, so a crash could bring an ended key back. *A copy of the database:* it overwrites what happened in the shop since. *SSH:* it opens the whole server.

**Consequences.** A stolen key can spoil drafts and fill the disk until it ends; the alarm watches the disk, and the hourly backup has the texts. A backup restored from before `--off` holds the key it had then: end it again. The log names each product saved. A category's words go public with its first product: read them before. A picture that no page names any more stays on the disk.

**Revisit when** a second holder needs a key at the same time, or the catalogue should be filled by a program all year.
