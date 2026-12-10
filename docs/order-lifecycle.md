# Order lifecycle

How each `OrderItem` moves from placement to delivery, claim resolution or refund, and how concurrent requests stay consistent. Status lives on `OrderItem`, never on `Order`; an order's headline state is derived from its items via `apps/orders/status.py` ([ADR-0003](decisions/0003-order-status-on-item-seven-states.md)).

- [Rules and concurrency](#rules-and-concurrency)
- [Statuses](#statuses)
- [Transitions](#transitions) and [every ordered pair](#every-ordered-pair)
- [Placement, unpaid cancellation and expiry](#placement-unpaid-cancellation-and-expiry)
- [Payment and delivery clocks](#payment-and-delivery-clocks)
- [Input requests, timeout ladder and holiday](#input-requests-timeout-ladder-and-holiday)
- [Operator queue](#operator-queue)
- [Delivery, warranty claims and retention](#delivery-warranty-claims-and-retention)
- [Paid cancellation, refunds and reconciliation](#paid-cancellation-refunds-and-reconciliation)
- [Support ownership matching](#support-ownership-matching)
- [History, notifications and customer delivery access](#history-notifications-and-customer-delivery-access)

## Rules and concurrency

- **Services own every transition.** Only functions in `apps/orders/services.py` and `apps/payments/services.py` write `OrderItem.status`.
- **One lock order everywhere:** buyer `User`, `Cart`, existing `Order` rows, `Payment`, `Product`, `Plan`, `DiscountCode`, then `OrderItem` (and `Refund`), each group ordered by primary key; paths that start or pause delivery clocks also take one shared advisory lock after payment rows and before items. Every service re-reads state and actor permissions under the lock.
- **Immutable history in the same transaction.** Every transition writes an `OrderItemEvent` row (`orders_event_immutable` trigger forbids `UPDATE`/`DELETE`). Same-status annotations record moved deadlines, holiday pauses/resumes and retention wipes.
- **Idempotent replays.** Repeated checkouts, cancellations, manual payments, deliveries, input submissions and claims either return the first committed result or refuse stale `expected_event_id` pages without double-writing.

## Statuses

| Status | Meaning |
|---|---|
| `PENDING_PAYMENT` | Placed and awaiting payment within the fixed 24-hour window. |
| `QUEUED` | Paid and queued for operator fulfilment (clock running, or paused during an open holiday / resumed wait). |
| `AWAITING_INPUT` | Waiting for required customer activation details; delivery clock unstarted or paused. |
| `DELIVERED` | Current credential set delivered (`delivered_at` required). |
| `REPLACEMENT_REQUESTED` | Open buyer or operator warranty claim after delivery. |
| `CANCELLED` | Ended without active delivery. Terminal unless a cancelled paid item moves to `REFUNDED` once its refund transfer is recorded. |
| `REFUNDED` | Refund transfer recorded (`Refund.status = executed`). Terminal. |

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
    AWAITING_INPUT --> CANCELLED: A8 supply failure or 21-day timeout
    DELIVERED --> REPLACEMENT_REQUESTED: A9 warranty claim
    REPLACEMENT_REQUESTED --> DELIVERED: A10a replaced or A10b rejected
    REPLACEMENT_REQUESTED --> CANCELLED: A11 warranty refund
    CANCELLED --> REFUNDED: A12 refund executed
    REFUNDED --> [*]
```

| ID | Change | Trigger | Actor |
|---|---|---|---|
| A1 | new → `PENDING_PAYMENT` | Checkout places order | customer |
| A2 | `PENDING_PAYMENT` → `QUEUED` | Exact manual payment verified (Telegram-required items continue immediately to A4) | operator |
| A3 | `PENDING_PAYMENT` → `CANCELLED` | 24-hour expiry sweep, customer cancel, or operator service call | system, customer, operator |
| A4 | `QUEUED` → `AWAITING_INPUT` | Activation details requested (or initial Telegram payment handoff) | operator |
| A5 | `QUEUED` → `DELIVERED` | Encrypted credential set stored | operator |
| A6 | `QUEUED` → `CANCELLED` | Supply failure; creates owed `Refund` when the refund amount is positive | operator |
| A7 | `AWAITING_INPUT` → `QUEUED` | Customer submits form input, or operator confirms receipt/resume | customer, operator |
| A8 | `AWAITING_INPUT` → `CANCELLED` | Supply failure, or details missing at 21:00 Tehran on day 21; creates owed `Refund` when the refund amount is positive | operator, system |
| A9 | `DELIVERED` → `REPLACEMENT_REQUESTED` | Warranty claim: by the buyer inside a reason's window, or recorded by the operator for a reason the item allows | customer, operator |
| A10a / A10b | `REPLACEMENT_REQUESTED` → `DELIVERED` | New delivery generation stored (`A10a`) or claim rejected with note (`A10b`) | operator |
| A11 | `REPLACEMENT_REQUESTED` → `CANCELLED` | Unreplaceable covered claim; creates owed `Refund` when the refund amount is positive | operator |
| A12 | `CANCELLED` → `REFUNDED` | Completed manual bank transfer recorded against owed `Refund` | operator |

### Every ordered pair

Among the 49 ordered pairs between the seven statuses, 11 transitions are built and 38 are forbidden (`PP` `PENDING_PAYMENT`, `Q` `QUEUED`, `AI` `AWAITING_INPUT`, `DEL` `DELIVERED`, `RR` `REPLACEMENT_REQUESTED`, `CAN` `CANCELLED`, `REF` `REFUNDED`). Revival (`A13`) and direct legacy import (`A14`) from [ADR-0003](decisions/0003-order-status-on-item-seven-states.md) are not built.

| from \ to | PP | Q | AI | DEL | RR | CAN | REF |
|---|---|---|---|---|---|---|---|
| new | **A1** | unpaid | unpaid | unpaid | unpaid | unpaid | unpaid |
| PP | no-op | **A2** | unpaid | unpaid | unpaid | **A3** | via-cancelled |
| Q | paid | no-op | **A4** | **A5** | undelivered | **A6** | via-cancelled |
| AI | paid | **A7** | no-op | resume-first | undelivered | **A8** | via-cancelled |
| DEL | paid | via-replacement | via-replacement | no-op | **A9** | via-replacement | via-cancelled |
| RR | paid | loop-only | loop-only | **A10a, A10b** | no-op | **A11** | via-cancelled |
| CAN | cancelled | cancelled | cancelled | cancelled | cancelled | no-op | **A12** |
| REF | terminal | terminal | terminal | terminal | terminal | terminal | no-op |

Reasons: `unpaid` (payment unverified), `paid` (never returns to pre-payment), `undelivered` (claims follow delivery), `resume-first` (must return to `QUEUED` to run/resume clock before delivery), `via-replacement` (post-delivery issues pass through `A9`), `via-cancelled` (`REFUNDED` requires `CANCELLED` + executed `Refund`), `loop-only` (claims resolve only to `DEL` or `CAN`), `cancelled` (leaves `CANCELLED` only for `REFUNDED` via `A12`), `terminal` (`REFUNDED` is final), `no-op` (no self-transitions).

## Placement, unpaid cancellation and expiry

`payments.services.checkout` locks buyer and cart and calls `orders.services.place_order`. In one transaction it refuses new orders while a holiday is open (after honouring exact `checkout_id` + `submission_digest` replays), expires overdue unpaid orders of that buyer, refuses a second live unpaid order, re-prices plans via `effective_price`, validates any `renews` delivered item ownership/eligibility, claims finite stock and `DiscountRedemption`, freezes product/policy/discount snapshots, encrypts `customer_input` and `OrderSupportIdentifier`, and clears the cart.

`cancel_unpaid_order` and the minute `expire_unpaid_orders` sweep release finite stock (where `stock_debited` is true and stock tracking remains enabled) and mark `DiscountRedemption.released_at` without touching paid items.

## Payment and delivery clocks

`record_manual_payment` verifies an exact whole-toman amount and `bank_ref` under buyer and order locks (`payment_one_verified_per_order` backs it in SQL) and calls `confirm_payment` (`A2`), setting `paid_at` and moving items to `QUEUED` (and Telegram-required items immediately to `AWAITING_INPUT` via `A4`). `can_pay_order` blocks expired/cancelled orders, missing non-Telegram input or conflicting open payment attempts.

`orders.clock.delivery_deadline` starts at the later of `paid_at` and first required-detail receipt (`input_received_at`). Elapsed purchased `delivery_hours` snap forward when landing outside Tehran's daily **10:00–22:00** support window, capped at **start + 48 hours** even outside support hours ([ADR-0009](decisions/0009-sla-clock-and-input-timeout-ladder.md)). `delay_supply` extends an unpaused `QUEUED` deadline by 1–72 hours with a required note.

## Input requests, timeout ladder and holiday

`request_input` (`A4`), `receive_input`/`resume_input` (`A7`) and customer `submit_customer_input` (`A7`, for non-Telegram email/username policies) key idempotency off `expected_event_id`. First receipt computes `due_at`; later requests set `sla_paused_at`, and resumption adds the paused duration and snaps into `10:00–22:00` Tehran without re-applying the initial 48h cap. Paused clocks hide deadlines from customer pages.

**Input-timeout ladder ([ADR-0009](decisions/0009-sla-clock-and-input-timeout-ladder.md)):** Anchored to the episode's `input_requested_at` and never paused by holidays (`OrderItem.input_notice` tracks sent steps; `climb_input_ladder` acts 10:00–22:00 Tehran):
- **+48 hours:** `input_reminder` naming the 20th Tehran day as the last day to send.
- **>7 days:** flagged on the panel dashboard and shown in overdue tone in the queue.
- **Day 14 Tehran:** `input_final_warning`.
- **Day 21 Tehran from 21:00:** cancelled (`A8`) for `input_timeout`, with a system-attributed owed `Refund` (`created_by = NULL`) when the refund amount is positive, returning the unit to stock.

**Holiday (`orders.holiday`):** An open `Holiday` row (`holiday_one_open`) stops all running `QUEUED` clocks (`sla_paused_at`), starts newly paid/resumed clocks stopped, closes new checkouts while keeping carts intact, blocks `delay_supply`, and still permits delivery. Ending the holiday shifts stopped deadlines forward once via `resumed_deadline`.

## Operator queue

The order list (`25` per page) tabs across queued work (sorted by earliest running deadline, overdue first, then paused), unpaid (by payment expiry), waiting-for-details (by oldest request), claims (by oldest delivery), renewals (paid items with `renews` awaiting delivery), owed refunds (oldest first, permission-gated) and all orders. Searching order number or email switches to all-orders and updates tab counts.

## Delivery, warranty claims and retention

`deliver_item` (`A5`) validates active staff permissions and `expected_event_id`, stores a `Delivery` with up to six encrypted `DeliveryField` lines, optional encrypted `note`, `expires_at` (required for full-period warranties, freezing `warranty_ends_on` and `first_expires_on`) and `actual_cost`. Double-submits from the same page warn that the typed values were not saved rather than feigning success.

**Warranty claims (`A9`):** A buyer (`open_customer_claim`) may claim `details_failed` within 48 hours of the current delivery (with `subscription_mismatch` too when the item is dated), `stopped_early` through the frozen `warranty_ends_on`, and `other` only while one of those is open; `other` requires encrypted buyer text up to 1,000 chars in `ClaimDetail`, plus an optional Telegram handle. The operator (`open_claim`) records a claim the customer reported with no time window: `details_failed`, `subscription_mismatch` or `stopped_early` on a dated item, only `details_failed` on an undated one, and never `other`, since the operator's note says what is wrong. `replace_delivery` (`A10a`) appends a new `Delivery` generation and adds extra supply cost without extending `warranty_ends_on`; `reject_claim` (`A10b`) records a note and returns to `DELIVERED`.

**Retention ([ADR-0007](decisions/0007-credential-encryption-key-escrow-retention.md)):** Daily `delete_expired_details` wipes encrypted deliveries, notes, `customer_input` and `ClaimDetail` 30 Tehran days after the later of `expires_at` and warranty end (at least 30 days after each replacement, 30 days after undelivered cancellation, and never while a claim is open).

## Paid cancellation, refunds and reconciliation

Voluntary post-payment cancellation does not exist. `cancel_paid_item` cancels only for `supply_failure` (`A6`/`A8`, full paid amount), `input_timeout` (`A8`, full paid amount + stock return) or `warranty_refund` (`A11`). Paid amount is `price_snapshot − discount_share`. Unreplaceable `details_failed`/`subscription_mismatch` chains (and undated covered items) owe the full paid amount; `stopped_early` owes unused Tehran calendar days from claim filing through `first_expires_on` inclusive over total days from first delivery through `first_expires_on` (for delivery on 22 November with a 21 December end, a claim on 2 December used 10 of 30 days, so 96,667 toman owes `96,667 × 20 ÷ 30 = 64,445`, half-up). Discount redemptions release only when every discounted item ends undelivered.

`payments.services.execute_refunds` records a completed manual transfer across selected owed `Refund` rows for an exact whole-toman total, card/Sheba `destination_last4`, `bank_ref` and Tehran `executed_at`, transitioning each item to `REFUNDED` (`A12`) under SQL trigger backstops. Daily Tehran reconciliation totals verified payments, newly owed refunds and executed transfers, warning on duplicate bank references across orders.

## Support ownership matching

Each order stores an encrypted 12-character `OrderSupportIdentifier` (excluding `0/O/1/I/L`), shown grouped on the signed-in owner's order page (`no-store`, `Content-Encoding: identity`) with owner-only rotation. Staff submit a customer-supplied code to a permission-checked comparison form that answers only match, mismatch or key-unavailable and grants no reveal or state-change authority.

## History, notifications and customer delivery access

`OrderItemEvent` drives both the full staff audit view and the customer/tracking timeline (hiding retention wipes and holiday pause/resume rows). Commit callbacks and minute discovery enqueue `purchase_confirmation`, `payment_confirmed`, `input_requested`, `input_reminder`, `input_final_warning`, `delivery_completed`, `supply_delayed` (dropped if superseded before send), `customer_claim` (operator email), `replacement_rejected`, `item_cancelled`, `item_refunded` and `renewal_reminder` ([ADR-0010](decisions/0010-event-log-and-notification-outbox.md)).

**Customer delivery access:** Owned order pages render only field titles and masks until confirmed for 10 minutes in the current browser session (`apps/orders/proof.py`). `web` sends the 6-digit code synchronously to the order's email (`OrderEmailRecovery` overrides `placement_email` when recovered) or by SMS to `placement_phone` — **SMS is available only while the account's current `User.phone` is non-empty and still matches `order.placement_phone`** ([ADR-0031](decisions/0031-sign-in-by-phone.md)). Reveal requires `DELIVERED` or `REPLACEMENT_REQUESTED`, uses POST, logs a `customer` `CredentialAccessLog` row before decrypting the latest generation, and disables caching and compression. If an order's email is lost, `manage.py recover_order_email <order_number> --operator-id <id> --email <addr>` (`--confirm` on step two) challenges the unchanged pre-order Telegram link before recording an `OrderEmailRecovery` row.
