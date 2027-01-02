# Order lifecycle

How each `OrderItem` moves from placement to delivery, claim resolution or refund. Status lives on `OrderItem`, never on `Order`, whose headline state is derived via `apps/orders/status.py` ([ADR-0003](decisions/0003-order-status-on-item-seven-states.md)).

## Rules and concurrency

- **Services own every transition.** Only `apps/orders/services.py` and `apps/payments/services.py` write `OrderItem.status`.
- **One lock order everywhere:** buyer `User`, `Cart`, existing `Order` rows, `Payment`, `Product`, `Plan`, `DiscountCode`, then `OrderItem` (and `Refund`), then `UnmatchedMoney`, each group ordered by primary key; paths that start or pause delivery clocks also take one shared advisory lock after payment rows and before items. Every service re-reads state and permissions under the lock.
- **Immutable history in the same transaction.** Every transition writes an `OrderItemEvent` row (`orders_event_immutable` trigger forbids `UPDATE`/`DELETE`). Same-status annotations record moved deadlines, holiday pauses/resumes and retention wipes.
- **Idempotent replays.** A repeated request returns the first committed result or is refused for a stale `expected_event_id`.

## Statuses

| Status | Meaning |
|---|---|
| `PENDING_PAYMENT` | Placed and awaiting payment within its 24-hour window. |
| `QUEUED` | Paid and waiting for delivery (clock paused in a holiday). |
| `AWAITING_INPUT` | Waiting for activation details; delivery clock unstarted or paused. |
| `DELIVERED` | Current credential set delivered (`delivered_at` required). |
| `REPLACEMENT_REQUESTED` | Open warranty claim after delivery. |
| `CANCELLED` | Ended without active delivery. Terminal unless its refund is recorded (`A12`) or its order is paid after all (`A13`). |
| `REFUNDED` | Refund transfer recorded (`Refund.status = executed`). Terminal unless the bank returns it (`A15`). |

## Transitions

```mermaid
stateDiagram-v2
    [*] --> PENDING_PAYMENT: A1 order placed
    PENDING_PAYMENT --> QUEUED: A2 payment verified
    PENDING_PAYMENT --> CANCELLED: A3 expired or cancelled
    QUEUED --> AWAITING_INPUT: A4 information requested
    AWAITING_INPUT --> QUEUED: A7 information received
    QUEUED --> DELIVERED: A5 delivered
    QUEUED --> CANCELLED: A6 supply failure
    AWAITING_INPUT --> CANCELLED: A8 supply failure or input timeout
    DELIVERED --> REPLACEMENT_REQUESTED: A9 warranty claim
    REPLACEMENT_REQUESTED --> DELIVERED: A10a replaced or A10b rejected
    REPLACEMENT_REQUESTED --> CANCELLED: A11 warranty refund
    CANCELLED --> REFUNDED: A12 refund executed
    CANCELLED --> QUEUED: A13 paid after all
    QUEUED --> PENDING_PAYMENT: A14 payment undone
    AWAITING_INPUT --> PENDING_PAYMENT: A14 payment undone
    REFUNDED --> CANCELLED: A15 transfer returned
    REFUNDED --> [*]
```

| ID | Change | Trigger | Actor |
|---|---|---|---|
| A1 | new → `PENDING_PAYMENT` | Checkout places order | customer |
| A2 | `PENDING_PAYMENT` → `QUEUED` | Exact manual payment verified (Telegram-required items continue immediately to A4) | operator |
| A3 | `PENDING_PAYMENT` → `CANCELLED` | 24-hour expiry sweep, customer cancel, or operator cancel with a reason | system, customer, operator |
| A4 | `QUEUED` → `AWAITING_INPUT` | Activation details requested (or initial Telegram payment handoff) | operator |
| A5 | `QUEUED` → `DELIVERED` | Encrypted credential set stored | operator |
| A6 | `QUEUED` → `CANCELLED` | Supply failure | operator |
| A7 | `AWAITING_INPUT` → `QUEUED` | Customer submits form input, or operator confirms receipt/resume | customer, operator |
| A8 | `AWAITING_INPUT` → `CANCELLED` | Supply failure, or details missing on the timeout day | operator, system |
| A9 | `DELIVERED` → `REPLACEMENT_REQUESTED` | Warranty claim, opened by the buyer or recorded by the operator | customer, operator |
| A10a / A10b | `REPLACEMENT_REQUESTED` → `DELIVERED` | New delivery generation stored (`A10a`) or rejected with an answer (`A10b`) | operator |
| A11 | `REPLACEMENT_REQUESTED` → `CANCELLED` | Unreplaceable covered claim | operator |
| A12 | `CANCELLED` → `REFUNDED` | Bank transfer recorded against owed `Refund` | operator |
| A13 | `CANCELLED` → `QUEUED` | Exact manual payment recorded after the sweep or the customer's cancel | operator |
| A14 | `QUEUED`, `AWAITING_INPUT` → `PENDING_PAYMENT` | Payment recorded on the wrong order undone | owner |
| A15 | `REFUNDED` → `CANCELLED` | Bank returned the refund transfer | owner |

### Every ordered pair

Of the 49 ordered pairs of statuses, 15 transitions are built and 34 forbidden (`PP` `PENDING_PAYMENT`, `Q` `QUEUED`, `AI` `AWAITING_INPUT`, `DEL` `DELIVERED`, `RR` `REPLACEMENT_REQUESTED`, `CAN` `CANCELLED`, `REF` `REFUNDED`).

| from \ to | PP | Q | AI | DEL | RR | CAN | REF |
|---|---|---|---|---|---|---|---|
| new | **A1** | unpaid | unpaid | unpaid | unpaid | unpaid | unpaid |
| PP | no-op | **A2** | unpaid | unpaid | unpaid | **A3** | via-cancelled |
| Q | **A14** | no-op | **A4** | **A5** | undelivered | **A6** | via-cancelled |
| AI | **A14** | **A7** | no-op | resume-first | undelivered | **A8** | via-cancelled |
| DEL | paid | via-replacement | via-replacement | no-op | **A9** | via-replacement | via-cancelled |
| RR | paid | loop-only | loop-only | **A10a, A10b** | no-op | **A11** | via-cancelled |
| CAN | cancelled | **A13** | cancelled | cancelled | cancelled | no-op | **A12** |
| REF | refunded | refunded | refunded | refunded | refunded | **A15** | no-op |

Reasons: `unpaid` (payment unverified), `paid` (its payment stays once delivered), `undelivered` (claims follow delivery), `resume-first` (must return to `QUEUED` first), `via-replacement` (post-delivery issues pass through `A9`), `via-cancelled` (`REFUNDED` requires `CANCELLED` + executed `Refund`), `loop-only` (claims resolve only to `DEL` or `CAN`), `cancelled` (leaves `CANCELLED` only via `A12` or `A13`), `refunded` (leaves `REFUNDED` only via `A15`).

## Placement, unpaid cancellation and expiry

`payments.services.checkout` locks buyer and cart and calls `orders.services.place_order`. In one transaction it honours `checkout_id` + `submission_digest` replays, refuses new orders during a holiday, expires the buyer's overdue unpaid orders, refuses a second live one or an eleventh order in 24 hours (cancelled ones count), re-prices plans via `effective_price`, checks each `renews` item (ended under 30 days ago), claims finite stock and `DiscountRedemption`, freezes product/policy/discount snapshots, encrypts `customer_input` and `OrderSupportIdentifier`, and clears the cart.

`cancel_unpaid_order` and the minute `expire_unpaid_orders` sweep release tracked stock and mark `DiscountRedemption.released_at`; paid items stay. A payment recorded afterwards (`A13`) takes back the stock still left and the code's use, even past its limit.

## Payment and delivery clocks

`record_manual_payment` takes the exact total and its `bank_ref`, sets `paid_at` and queues the items (`A2`); `payment_one_verified_per_order` backs it in SQL. `can_pay_order` accepts an order expired or cancelled by its customer but blocks one the operator cancelled, missing non-Telegram input or conflicting open payment attempts.

`undo_payment` (`A14`) works while every item still waits. The `undone` `Payment` stays and counts nowhere. The order returns to where that payment found it: unpaid with a new 24 hours, or closed again (`A3`) as of its first closing.

`orders.clock.delivery_deadline` starts at the later of `paid_at` and first required-detail receipt (`input_received_at`). Purchased `delivery_hours` ending outside Tehran's **10:00–20:00** support window snap forward, capped at **start + 48 hours**, even outside it ([ADR-0009](decisions/0009-sla-clock-and-input-timeout-ladder.md)). `delay_supply` extends an unpaused `QUEUED` deadline (from now once late) by 1–72 hours (`delayed_deadline`) with a required note.

## Input requests, timeout ladder and holiday

`request_input` is `A4`, with an optional line the customer reads above the box (`OrderItem.input_question`, cleared by the next receipt and by retention); `receive_input`, `resume_input` (which may save a Gmail or username sent on Telegram, by the customer form's own rules, never a password) and the customer's `submit_customer_input` (non-Telegram email/username policies) are `A7`. First receipt computes `due_at`; later requests set `sla_paused_at`, and resumption adds the paused duration and snaps into `10:00–20:00` Tehran without the 48h cap. Paused clocks hide deadlines from customer pages.

**Input-timeout ladder ([ADR-0009](decisions/0009-sla-clock-and-input-timeout-ladder.md)):** Anchored to the episode's `input_requested_at` and never paused by holidays (`OrderItem.input_notice` tracks steps; `climb_input_ladder` acts 10:00–20:00 Tehran):
- **+48 hours:** `input_reminder` naming the 20th Tehran day as the last.
- **>7 days:** flagged on the dashboard and in the queue.
- **Day 14 Tehran:** `input_final_warning`, storing `input_cancel_on`: day 21, or 7 days after a late warning.
- **That day from 19:00:** cancelled (`A8`) for `input_timeout`, with a system `Refund` (`created_by = NULL`) and its unit back in stock.

**Holiday (`orders.holiday`):** An open `Holiday` row (`holiday_one_open`) stops all running `QUEUED` clocks (`sla_paused_at`), starts newly paid/resumed clocks stopped, closes new checkouts but keeps carts, blocks `delay_supply`, and permits delivery. Its end shifts stopped deadlines forward once via `resumed_deadline`.

## Delivery, warranty claims and retention

`deliver_item` (`A5`) stores a `Delivery` with up to six encrypted `DeliveryField` lines, optional encrypted `note`, `expires_at` (required for full-period warranties, freezing `warranty_ends_on` and `first_expires_on`) and `actual_cost`. An early renewal's warranty and refund days start after the old period (`period_first_day`); claims open at delivery. A double submit warns its values were not saved.

**Warranty claims (`A9`):** A buyer (`open_customer_claim`) may claim `details_failed` within 48 hours of the current delivery (with `subscription_mismatch` too when the item is dated), `stopped_early` through the frozen `warranty_ends_on`, and `other` only while one of those is open; `other` requires encrypted buyer text up to 1,000 chars in `ClaimDetail`, plus an optional Telegram handle. The operator (`open_claim`) records a reported claim with no time window: `details_failed`, `stopped_early` on a dated or covered item, `subscription_mismatch` on a dated one, never `other`. `replace_delivery` (`A10a`) appends a new `Delivery` generation and adds extra supply cost without extending `warranty_ends_on`; `reject_claim` (`A10b`) needs an `answer` the customer reads on their order page, encrypted in `ClaimDetail`; the private note is optional, and a fixed private line takes its place, since a rejection's event note is never empty and a replacement's always is. That note tells the two apart after retention. A second request that differs from the open one is refused with its text kept; the same one again is a success.

**Retention ([ADR-0007](decisions/0007-credential-encryption-key-escrow-retention.md)):** Daily `delete_expired_details` wipes encrypted deliveries, notes, `customer_input` and `ClaimDetail` 30 Tehran days after the later of `expires_at` and warranty end (at least 30 days after each replacement, 30 days after undelivered cancellation, never under an open claim or an undelivered renewal).

## Paid cancellation, refunds and reconciliation

`cancel_paid_item` cancels only for `supply_failure` (`A6`/`A8`), `input_timeout` (`A8`) or `warranty_refund` (`A11`), and records an owed `Refund` when its amount is positive. The first two and unreplaceable `details_failed`/`subscription_mismatch` chains owe the full paid amount, `price_snapshot − discount_share`; `stopped_early` owes the warranty's Tehran days left, from the claim through `warranty_ends_on`, over all its days from the period's start (10 of 30 days used: `96,667 × 20 ÷ 30 = 64,445` toman, half-up). Discount redemptions release only when every discounted item ends undelivered.

`payments.services.execute_refunds` records one transfer for selected owed `Refund` rows: exact total, card/Sheba `destination_last4`, `bank_ref` and Tehran `executed_at`, moving each item to `REFUNDED` (`A12`). A transfer dated before its cancellation needs confirming. `return_transfer` (`A15`) makes a returned transfer's refunds owed again and keeps it as a `ReturnedTransfer`.

`UnmatchedMoney` lists money beyond or without an order's payment: owed, and on the panel's first page and every daily check, until closed once as used for a payment (undoing it reopens the row), returned, or (owner only) a mistake.

Daily Tehran reconciliation and the order report count each movement once, on its bank day. A bank reference on another order warns.

## Support ownership matching

Each order stores an encrypted 12-character `OrderSupportIdentifier`, shown to its buyer, who alone can rotate it. Staff compare a customer's code in a form that answers only match, mismatch or key-unavailable.

## History, notifications and customer delivery access

`OrderItemEvent` drives the full staff history and the customer/tracking timeline (without retention wipes and holiday rows). Commit callbacks and minute discovery enqueue `purchase_confirmation`, `payment_confirmed`, `payment_undone`, `input_requested`, `input_reminder`, `input_final_warning`, `delivery_completed`, `customer_claim` (operator email), `replacement_rejected`, `supply_delayed`, `item_cancelled` (outdated ones are dropped), `item_refunded`, `refund_returned` and `renewal_reminder` ([ADR-0010](decisions/0010-event-log-and-notification-outbox.md)).

**Customer delivery access:** Order pages render only field titles and masks until a code confirms the browser session for 10 minutes (`apps/orders/proof.py`). `web` sends the 6-digit code synchronously to the order's email (`OrderEmailRecovery` overrides `placement_email` when recovered) or by SMS to `placement_phone` — **SMS only while the account's current `User.phone` still matches a non-empty `order.placement_phone`** ([ADR-0031](decisions/0031-sign-in-by-phone.md)). Reveal requires `DELIVERED` or `REPLACEMENT_REQUESTED`, answers on the order page itself, uses POST, logs a `customer` `CredentialAccessLog` row before decrypting, and disables caching and compression. `manage.py recover_order_email` replaces a lost order email once a code sent to the unchanged pre-order Telegram link is confirmed.

**The customer's order page** opens with the state, what happens next and its one action, then four sections with addresses of their own: `#order-delivery`, `#order-requests`, `#order-purchase` and `#order-tracking`. The state picks the first one shown; without JavaScript all are open. A rejection leads the page for 7 days. The list opens on every order, the most urgent first. A review is offered and accepted only for a delivered item without an open request. Card digits and the bank reference of a refund stay in the panel, and the public tracking page shows neither money, lateness nor the number of units.
