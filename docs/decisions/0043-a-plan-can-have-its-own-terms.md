# ADR-0043 — A plan can have its own terms

**Status:** Accepted · 2026-12-30 · adds to [ADR-0028](0028-product-page-content-model.md)

**Context:** Delivery, warranty, renewal and the notes before buying belonged to the product. A weekly and a yearly plan of one service often differ in exactly these, so the page could be true for only one of them, and an order kept the wrong warranty.

**Decision:** Each of these fields also exists on `Plan`, where empty means «مثل محصول». `Plan.terms` answers with the product, or with a copy of it that has the plan's own values in place. The page, the cart, the order's snapshot, renewal and the comparison with a supplier's offer all ask it.

- **Nothing is copied.** The operator types only what differs. A term changed on the product reaches every plan that has none of its own.
- **«موضوعیت ندارد» in a text removes it for that plan,** since an empty box already has a meaning.
- **A plan's own hours put the product's sentence about time aside,** because that sentence stands in for the product's hours.
- **The page holds each different answer once and shows the chosen plan's.** A click swaps them without a request, and `?plan=` does the same without a script. Plans that agree leave the page as it was.
- **A card shows the delivery of the plan whose price it shows.**

What the service is stays with the product: its features, sections, questions and pictures. A plan that differs in those is another product.

**Rejected:** Filling a new plan from the one before it. The copies would go stale one by one, and nobody could tell a deliberate difference from a forgotten one.

**Amendment — 2026-12-31: a warranty is any number of days.** Suppliers give 3, 7, 25 or 28 days, and a list of two could only promise more or less than what was bought. By the owner's decision the operator types the number, from 1 to 3660, or chooses «بدون گارانتی» or «تا پایان دوره». It is still one text in one column, `days_<n>`, so orders, refunds and the catalogue's files read old and new values alike and no table changes. Every number is said the same way: «تا ۲۵ روز پس از تحویل». A warranty still ends with its subscription, so a plan shorter than the typed days says «تا پایان دوره». Before a rollback to an older version, a number other than 7 or 28 has to be changed first, because that version counts it as no warranty.

**Amendment — 2026-12-31: a supplier can have its own terms too.** One plan is bought from several suppliers, and one gives 28 days where the next gives 3. By the owner's decision each supplier of a plan has terms of its own, typed on the plan's supply page, where empty means «مثل پلن». They cover the warranty, the hours and the notes; the kind of delivery and the renewal stay the plan's. When the shop goes to another supplier, that one's terms are written on the plan together with its cost and stock, so the page, the cart, checkout and the next order all say them at once. An order keeps what it was sold with. Once all have run out the first one's stand on the page, and while no offer fits the plan the last one's stay, as its cost does. An offer is compared with what the plan promises when it is bought there, so a change of supplier never asks for a new confirmation. An older version leaves the two new columns alone and shows the plan's own terms; an offer accepted despite a difference then has to be confirmed again where its supplier has another warranty.
