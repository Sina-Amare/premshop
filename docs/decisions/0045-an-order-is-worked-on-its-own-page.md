# ADR-0045 — An order is worked on its own page

**Status:** Accepted · 2027-01-02

**Context.** Work happens where the need appears ([0034](0034-panel-organised-by-task.md)), but an order was the exception. Delivering, answering a replacement request, recording a payment or a transfer and cancelling each had a page of its own, apart from what the work needed. One replacement took eight page loads, and the customer's words and the old account had to be remembered from one page to the next, often on a phone.

**Decision.**

- **Two pages.** The list has one tab for each kind of work, and everything else is done on the order's page (`apps/orders/admin.py`, `panel_steps.py`, `order_page.py`). It opens its most urgent work at the top; `?item=` opens another product's. Requests, money and history are tabs under it.
- **One filled button, for the work that waits.** Rarer turns are folded rows under it. Equal answers (a new product, a rejection, a refund) are a radio set that shows only the chosen one's form.
- **What the work needs stands beside its form**, and above it on a phone. A customer's request is the work itself, so its words stand in the main column right over the answers. Nothing is said twice: the tabs leave out the request that is open above.
- **A secret is a button that turns into the value**, with a copy button and «بستن», and never a page of its own. What opens by itself, and how it is logged, is in [0007](0007-credential-encryption-key-escrow-retention.md).
- **Every form is a plain POST whose answer is the whole page**, so the work can be done without a script. `static/js/admin-orders.js` sends the form from where it stands and replaces only the part of the same name (`data-swap`, `data-part`). When the order has moved on meanwhile, the whole page is drawn again and what was typed in its other forms is carried over. `expected_event_id` guards every form as before.
- **The old addresses stay.** Each opens the order with that work open, or says in one line that it is over, so Back never leads to a form that can be sent twice.

**Alternatives.**

- *One mixed list of all that waits.* Each kind has its own order and its own next one. Mixed, a late delivery and an old refund have no common measure.
- *A window over the list.* It has no address to return to, and a phone has no room for it.
- *A page that asks the server for its parts as data.* A second way to draw each part, and nothing left without a script.
- *Correcting a delivery in one step.* A delivery is never rewritten. A correction stays a request and a new delivery, now on one page with the old titles filled in.

**Consequences.** Delivering, answering and recording take two page loads, and a correction three. The order's page carries more than one form, so a new one needs its own `data-swap` name and its `expected_event_id`. The page may hold an opened value, so it is never cached or compressed.

**Revisit when** a second person works the same list at the same time, or when a kind of work no longer fits beside what it needs.
