# ADR-0018 — Persistent cross-device cart and fully anonymous browsing

**Status:** Accepted · 2026-09-01 · supersedes [ADR-0011](0011-buy-now-checkout-no-cart.md) · **revised 2026-09-01** (the session-only cart decided earlier the same day is superseded by the design below)

**Context:** ADR-0011 cut the cart because nobody had asked to combine products. With a per-order card-to-card transfer nobody *could* — two products meant two transfers and two operator matches, so the absence of demand measured the payment rail, not the customer. A gateway ([ADR-0019](0019-payment-gateway.md)) makes one payment for N products cost nothing extra. The first version of this ADR then put the cart in the session and refused a table. That was too weak: a cart that lives in one browser's session is gone the moment the customer opens the shop on their phone, and every platform this shop is judged against — Digikala, the app stores, any account-based shop — carries a cart across devices. A customer who fills a cart on a laptop and finds it empty on a phone concludes the site is broken, which is the exact doubt this shop cannot afford. Separately, a shop that demands a login before it will show a price loses the browser who is still deciding whether this site is real.

**Decision:**

**Two tables, in their own `cart` app.** `Cart` and `CartItem` do not live in `orders`. The `cart` app imports `core`, `accounts` and `catalog`; it is imported by `payments` (which resolves a cart into order lines at checkout) and by `panel`. It does **not** import `orders`, and `orders` never imports it — that one-way edge is what keeps `orders` ignorant of how a cart is stored, and it is the reason `orders.place_order` can take a plain `Sequence[OrderLine]`. The tables are created by `cart/0001`, alongside the discount tables, not by `orders/0001`.

- **`Cart`:** `user` (FK → `User`, nullable, **UNIQUE** when set) · `session_key` (varchar(40), nullable, indexed) · `created_at` · `updated_at`. `CHECK`: **exactly one** of `user` and `session_key` is set. A cart is therefore either a guest cart or an account cart, never both and never neither.
- **`CartItem`:** `cart` (FK → `Cart`, `CASCADE`) · `plan` (FK → `Plan`, `PROTECT`) · `quantity` (smallint, `CHECK BETWEEN 1 AND 10`) · `added_at`. **UNIQUE (`cart`, `plan`)** — adding a plan already in the cart raises its quantity, it does not add a second line.

**A plan that requires customer input is limited to quantity 1.** Each `OrderItem` is a separate credential with its own lifecycle, so three units of such a plan would need three separate inputs, and a checkout form collecting three account passwords for one line is a UI nobody has asked for. The cart refuses the second unit with a clear message, and checkout re-validates the same rule before the payment is initiated. The consequence is the shape the services already assume: `customer_inputs` is a mapping of plan id to a **single string**, not to a list. *Flips when* a customer genuinely needs several units of an input-requiring plan — and the answer then is per-item inputs on the checkout form, never one value silently reused across items.

**The cart stores only plan and quantity.** No price, no product name, no image URL, no discount. Every amount shown or charged is recomputed from the database through `effective_price` ([ADR-0021](0021-promotional-pricing.md)) at render, again at checkout, and only then snapshotted onto the `OrderItem`. Nothing the browser sends is ever a money input; the cart is a list of *intentions*, and the server prices them. This rule is unchanged from the session version and is the reason a persistent cart is safe to keep for weeks.

**A signed-out visitor's cart is keyed by `session_key`, and the session is configured to outlive the browser window:** `SESSION_EXPIRE_AT_BROWSER_CLOSE = False`, `SESSION_COOKIE_AGE = 30 days`. A guest who closes the tab and comes back tomorrow finds their cart.

**A signed-in customer's cart is keyed by `user`,** so it follows them to any device they sign in on. This is the whole point of the revision.

**On login the guest cart merges into the account's cart.** One rule, stated once:

- If the account has **no** cart, the guest cart is **claimed** — set `user`, clear `session_key`. `added_at` on every line is preserved, so the merge is invisible.
- If the account **has** a cart, quantities are **summed per plan** and clamped to the per-line maximum of 10. Plans only the guest cart had are moved over. The guest cart row is then deleted.
- The merge is the part customers actually notice going wrong, so it gets **its own test** covering all three shapes: empty account cart, overlapping plans, and a sum that exceeds the clamp.

**A daily beat task deletes guest carts untouched for 30 days** (`session_key` set and `updated_at` older than 30 days). `CartItem` rows go with them by cascade. Account carts are never swept — a cart is a stated intention and the customer's to keep.

**Checkout consumes the cart and clears it inside the order-creation transaction.** The cart rows are deleted in the same transaction that creates the `Order` and its items, so a customer never ends up with both an order and the cart that produced it. `payments.checkout(...)` resolves the cart into `OrderLine` values first and hands those to `orders.place_order` — the orders app never learns how a cart is stored.

**Checkout re-validates** availability and current price before the payment is initiated, and shows the customer the line items, subtotal, discount and total they are actually about to pay — a price that moved between adding and paying is surfaced, not silently charged.

The cart page allows quantity change and removal; the header shows an item count. Money on both follows [ADR-0016](0016-brand-and-type.md) and `../design-language.md`: Persian digits, ASCII thousands separator, toman only, the currency word lighter than the numeral, tabular figures so a totals column aligns, and subtotal / discount / total as three distinct ledger lines.

**Browsing is anonymous end to end** — catalog, product pages, plan pages, search. Identity is collected *inside* checkout by the inline email+OTP flow of [ADR-0012](0012-auth-email-otp.md), which already doubles as account creation and email verification. Profile details (name, phone beyond the checkout field, Telegram link) are completed later from the customer dashboard. There is no sign-in wall in front of the shop.

**Alternatives considered:**

- **Session cart, no table** — this was the previous decision in this same round, and it lost on one fact: session data is bound to one browser, so the cart cannot follow a customer to a second device. That is table stakes on every platform this shop is compared to, and its absence reads as a broken site rather than a missing feature. Its stated savings were real but small — no purge job, no merge code — and both turned out to be one scheduled delete and one tested function, not a background system to own forever. Its two genuinely good rules survive intact here: the cart stores no prices, and identity is collected inside checkout.
- **Cookie cart** — the same shape as the session cart with the state moved client-side, which makes it forgeable and size-capped while still being per-device. Strictly worse than the session cart it was meant to improve on.
- **Buy-now only** (keep ADR-0011) — the reason it held is gone with the rail, and an absent cart now reads to customers as an unfinished site.

**Consequences:** Two new tables, one merge function, one daily purge task, and a cart that behaves the way customers expect. Because the cart carries no prices, a price change or a promotion starting mid-cart is not a discrepancy to reconcile but simply the new price, shown before payment — and a 30-day-old cart is as safe as a 30-second-old one. The `CHECK` on `Cart` means "one cart per identity" is enforced by the database, not by careful code: a duplicate guest-to-user claim fails loudly instead of silently splitting a customer's cart in two.


## Amendment — 2026-10-26: cart implementation

Cart tables land in cart 0001; discount tables already landed in orders 0001. Guest session keys are unique, and an empty key is invalid. Add and quantity edits reject an excess over the current Plan.max_quantity rather than clamping it; login merges cap imported quantities to that same limit, with a notice. Input-requiring plans remain limited to one.

Guest mutations set a per-session 30-day expiry; login restores its previous expiry rather than increasing the global authenticated-session lifetime. The guest-cart id lives in server-side session data so the login signal can find it after session-key rotation; cart reads never authorize from a request-supplied id. The merge and edits hold account/cart locks. A cleanup command exists; daily scheduling waits for the job runner. Checkout, discount application and order-page interfaces remain unbuilt.


### Follow-up — 2026-10-26: session rotation and in-flight edits

An edit from an already-started anonymous request can arrive after login rotates its session. Guest mutations now lock and validate the DB Session before locking the cart, and persist the guest reference in the same transaction. Login locks and refreshes that original Session before rotation and receiver execution, all atomically; admin acquires this lock before authentication. A stale guest request is rejected rather than creating a second cart. Two reproduced interleavings cover delayed edits and a first addition after login had cached the session.

### Follow-up — 2026-10-26: stock holds and in-place additions

Plan.stock_quantity is a nullable nonnegative total, including reserved units; null keeps an existing plan unlimited. CartItem.reserved_until holds a finite plan's units for twenty minutes. Availability subtracts only unexpired reservations, so expiry frees units without deleting the cart or waiting for a task. Reducing/removing releases units immediately. Reads and quantity edits keep a live deadline; an expired selection stays in the cart, contributes no payable amount, and needs an explicit reservation against current stock.

Mutations lock the owner, cart and then Plan; merges lock all affected plans in primary-key order. Stock validation and writes share one transaction. Merges preserve the earlier live deadline and cap imported quantities against stock and the plan limit. Admin refuses a total below live reservations and shows available/reserved counts. Enabling finite stock does not silently reserve older, untimed selections. Checkout must implement atomic reservation transfer and payment expiry before customers can proceed to payment.

With JavaScript, adding stays on the product page and updates one accessible toast with a cart link. The pending button blocks overlapping clicks; uncertain network results are not retried automatically. HTML forms remain the fallback. Product/cart controls use current stock, with periodic refresh while visible and server revalidation on every mutation. No price comes from JavaScript, and no checkout or payment action exists in this slice.

### Correction — 2026-10-26: expired selections during login

Sign-in never creates a new twenty-minute window. If every contributing hold has expired, merging or claiming keeps the selection with no deadline until the customer reserves again. When matching selections include a live hold, their quantities may combine against current stock under its earliest live deadline. This keeps a surviving hold without renewing it.

### Follow-up — 2026-10-26: account locks and admin history

Account serialization uses PostgreSQL FOR NO KEY UPDATE. It still serializes cart edits/merges and prevents concurrent user changes, while permitting foreign-key checks on that user. A stronger FOR UPDATE created a cycle when the same operator edited stock and their own cart: the cart held User while waiting on Plan; admin held Plan while its history row waited on User. Both edit and merge interleavings reproduced the deadlock before the correction. Session, Cart and Plan lock modes stay as specified above.

### Amendment — 2026-10-27: selections without stock reservations

A cart records purchase intentions without reserving stock. There is no cart deadline or countdown, and adding a selection does not reduce availability for another customer. Current stock, publication status, per-line limits and server prices are checked on additions, edits and reads. The reservation column is removed; reversing that migration restores a nullable column, while a database backup preserves its former timestamps.

Stock changes never silently remove a selection. Unavailable rows stay visible with a restock-support link and an explicit removal action. Invalid quantities stay visible for correction. Either condition blocks the cart's readiness to proceed, even when other rows have a valid subtotal. A login merge keeps selections up to the per-line policy limit without clamping them to stock; a stock shortage remains visible for the customer to resolve.

The alternative was to retain timed holds with a less technical duration label. Untimed selections avoid expiry confusion and stock being held by customers who are still browsing. Checkout remains unbuilt and must atomically recheck and claim stock when it creates an order, with its own bounded payment lifecycle. Cart availability alone must never authorize a payment or guarantee delivery. Revisit cart holds only if measured demand makes an order-stage claim insufficient.

### Amendment — 2026-12-25: signing in ends the guest session's time

A guest's cart still gives the session 30 days from its last change. Signing in no longer puts back the expiry the session had before the cart: the sign-in sets its own fixed end ([ADR-0031](0031-sign-in-by-phone.md)), whether or not there was a guest cart.

### Amendment — 2026-12-30: a cart does not keep a plan

`CartItem.plan` is `CASCADE`, no longer `PROTECT`. An account's cart is never swept, so one line in a forgotten cart kept a plan, and with it its product, from ever being deleted, and no page of the panel can empty a customer's cart. The delete page says how many customers' carts lose the line. Only an order keeps a plan. Stock and publication still never remove a selection.
