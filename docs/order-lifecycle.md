# Order lifecycle

How each `OrderItem` moves from placement to delivery, claim resolution or refund. Status lives on `OrderItem`, never on `Order`; an order's headline state is derived via `apps/orders/status.py` ([ADR-0003](decisions/0003-order-status-on-item-seven-states.md)).

## Rules and concurrency

- **Services own every transition.** Only functions in `apps/orders/services.py` and `apps/payments/services.py` write `OrderItem.status`.
- **One lock order everywhere:** buyer `User`, `Cart`, existing `Order` rows, `Payment`, `Product`, `Plan`, `DiscountCode`, then `OrderItem` (and `Refund`), each group ordered by primary key; paths that start or pause delivery clocks also take one shared advisory lock after payment rows and before items. Every service re-reads state and actor permissions under the lock.
- **Immutable history in the same transaction.** Every transition writes an `OrderItemEvent` row (`orders_event_immutable` trigger forbids `UPDATE`/`DELETE`). Same-status annotations record moved deadlines, holiday pauses/resumes and retention wipes.
- **Idempotent replays.** Repeated checkouts, cancellations, manual payments, deliveries, input submissions and claims return the first committed result or refuse a stale `expected_event_id`.

## Statuses

| Status | Meaning |
|---|---|
| `PENDING_PAYMENT` | Placed and awaiting payment within its 24-hour window. |
| `QUEUED` | Paid and waiting for delivery (clock running, or paused by a holiday). |
| `AWAITING_INPUT` | Waiting for activation details; delivery clock unstarted or paused. |
| `DELIVERED` | Current credential set delivered (`delivered_at` required). |
| `REPLACEMENT_REQUESTED` | Open warranty claim after delivery. |
| `CANCELLED` | Ended without active delivery. Terminal unless its refund is recorded (`A12`) or its order is paid after all (`A13`). |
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
    CANCELLED --> QUEUED: A13 paid after all
    QUEUED --> PENDING_PAYMENT: A14 payment undone
    AWAITING_INPUT --> PENDING_PAYMENT: A14 payment undone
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
| A8 | `AWAITING_INPUT` → `CANCELLED` | Supply failure, or details missing at 21:00 Tehran on day 21 | operator, system |
| A9 | `DELIVERED` → `REPLACEMENT_REQUESTED` | Warranty claim, opened by the buyer or recorded by the operator | customer, operator |
| A10a / A10b | `REPLACEMENT_REQUESTED` → `DELIVERED` | New delivery generation stored (`A10a`) or claim rejected with note (`A10b`) | operator |
| A11 | `REPLACEMENT_REQUESTED` → `CANCELLED` | Unreplaceable covered claim | operator |
| A12 | `CANCELLED` → `REFUNDED` | Completed manual bank transfer recorded against owed `Refund` | operator |
| A13 | `CANCELLED` → `QUEUED` | Exact manual payment recorded after the sweep or the customer's cancel | operator |
| A14 | `QUEUED`, `AWAITING_INPUT` → `PENDING_PAYMENT` | Payment recorded on the wrong order undone | owner |

### Every ordered pair

Of the 49 ordered pairs of statuses, 14 transitions are built and 35 forbidden (`PP` `PENDING_PAYMENT`, `Q` `QUEUED`, `AI` `AWAITING_INPUT`, `DEL` `DELIVERED`, `RR` `REPLACEMENT_REQUESTED`, `CAN` `CANCELLED`, `REF` `REFUNDED`).

| from \ to | PP | Q | AI | DEL | RR | CAN | REF |
|---|---|---|---|---|---|---|---|
| new | **A1** | unpaid | unpaid | unpaid | unpaid | unpaid | unpaid |
| PP | no-op | **A2** | unpaid | unpaid | unpaid | **A3** | via-cancelled |
| Q | **A14** | no-op | **A4** | **A5** | undelivered | **A6** | via-cancelled |
| AI | **A14** | **A7** | no-op | resume-first | undelivered | **A8** | via-cancelled |
| DEL | paid | via-replacement | via-replacement | no-op | **A9** | via-replacement | via-cancelled |
| RR | paid | loop-only | loop-only | **A10a, A10b** | no-op | **A11** | via-cancelled |
| CAN | cancelled | **A13** | cancelled | cancelled | cancelled | no-op | **A12** |
| REF | terminal | terminal | terminal | terminal | terminal | terminal | no-op |

Reasons: `unpaid` (payment unverified), `paid` (its payment stays once delivered), `undelivered` (claims follow delivery), `resume-first` (must return to `QUEUED` first), `via-replacement` (post-delivery issues pass through `A9`), `via-cancelled` (`REFUNDED` requires `CANCELLED` + executed `Refund`), `loop-only` (claims resolve only to `DEL` or `CAN`), `cancelled` (leaves `CANCELLED` only via `A12` or `A13`), `terminal` (`REFUNDED` is final).

## Placement, unpaid cancellation and expiry

`payments.services.checkout` locks buyer and cart and calls `orders.services.place_order`. In one transaction it honours exact `checkout_id` + `submission_digest` replays, refuses new orders during a holiday, expires the buyer's overdue unpaid orders, refuses a second live one, re-prices plans via `effective_price`, validates any `renews` item, claims finite stock and `DiscountRedemption`, freezes product/policy/discount snapshots, encrypts `customer_input` and `OrderSupportIdentifier`, and clears the cart.

`cancel_unpaid_order` and the minute `expire_unpaid_orders` sweep release finite stock (where `stock_debited` and still tracked) and mark `DiscountRedemption.released_at` without touching paid items. A payment recorded afterwards (`A13`) takes back the stock still left and the code's use, even past its limit.

## Payment and delivery clocks

`record_manual_payment` verifies an exact whole-toman amount and `bank_ref` under buyer and order locks (`payment_one_verified_per_order` backs it in SQL) and calls `confirm_payment` (`A2`), setting `paid_at` and moving items to `QUEUED`. `can_pay_order` accepts an order expired or cancelled by its customer but blocks one the operator cancelled, missing non-Telegram input or conflicting open payment attempts.

`undo_payment` (`A14`, active superusers only) works while every item still waits. A trigger keeps the `undone` `Payment`, which counts nowhere. The order returns to where that payment found it: unpaid with a new 24 hours, or closed again (`A3`) as of its first closing.

`orders.clock.delivery_deadline` starts at the later of `paid_at` and first required-detail receipt (`input_received_at`). Purchased `delivery_hours` snap forward when they end outside Tehran's **10:00–22:00** support window, capped at **start + 48 hours**, even outside it ([ADR-0009](decisions/0009-sla-clock-and-input-timeout-ladder.md)). `delay_supply` extends an unpaused `QUEUED` deadline (from now once late) by 1–72 hours with a required note.

## Input requests, timeout ladder and holiday

`request_input` (`A4`), `receive_input`/`resume_input` (`A7`) and customer `submit_customer_input` (`A7`, for non-Telegram email/username policies) key idempotency off `expected_event_id`. First receipt computes `due_at`; later requests set `sla_paused_at`, and resumption adds the paused duration and snaps into `10:00–22:00` Tehran without re-applying the initial 48h cap. Paused clocks hide deadlines from customer pages.

**Input-timeout ladder ([ADR-0009](decisions/0009-sla-clock-and-input-timeout-ladder.md)):** Anchored to the episode's `input_requested_at` and never paused by holidays (`OrderItem.input_notice` tracks sent steps; `climb_input_ladder` acts 10:00–22:00 Tehran):
- **+48 hours:** `input_reminder` naming the 20th Tehran day as the last day to send.
- **>7 days:** flagged on the panel dashboard and shown in overdue tone in the queue.
- **Day 14 Tehran:** `input_final_warning`.
- **Day 21 Tehran from 21:00:** cancelled (`A8`) for `input_timeout`, with a system-attributed `Refund` (`created_by = NULL`), returning the unit to stock.

**Holiday (`orders.holiday`):** An open `Holiday` row (`holiday_one_open`) stops all running `QUEUED` clocks (`sla_paused_at`), starts newly paid/resumed clocks stopped, closes new checkouts but keeps carts, blocks `delay_supply`, and permits delivery. Ending the holiday shifts stopped deadlines forward once via `resumed_deadline`.

## Delivery, warranty claims and retention

`deliver_item` (`A5`) validates active staff permissions and `expected_event_id`, stores a `Delivery` with up to six encrypted `DeliveryField` lines, optional encrypted `note`, `expires_at` (required for full-period warranties, freezing `warranty_ends_on` and `first_expires_on`) and `actual_cost`. A double submit warns that its values were not saved.

**Warranty claims (`A9`):** A buyer (`open_customer_claim`) may claim `details_failed` within 48 hours of the current delivery (with `subscription_mismatch` too when the item is dated), `stopped_early` through the frozen `warranty_ends_on`, and `other` only while one of those is open; `other` requires encrypted buyer text up to 1,000 chars in `ClaimDetail`, plus an optional Telegram handle. The operator (`open_claim`) records a reported claim with no time window: `details_failed`, `stopped_early` on a dated or covered item, `subscription_mismatch` on a dated one, never `other`. `replace_delivery` (`A10a`) appends a new `Delivery` generation and adds extra supply cost without extending `warranty_ends_on`; `reject_claim` (`A10b`) records a note and returns to `DELIVERED`.

**Retention ([ADR-0007](decisions/0007-credential-encryption-key-escrow-retention.md)):** Daily `delete_expired_details` wipes encrypted deliveries, notes, `customer_input` and `ClaimDetail` 30 Tehran days after the later of `expires_at` and warranty end (at least 30 days after each replacement, 30 days after undelivered cancellation, and never while a claim is open).

## Paid cancellation, refunds and reconciliation

After payment `cancel_paid_item` cancels only for `supply_failure` (`A6`/`A8`, full paid amount), `input_timeout` (`A8`, full paid amount + stock return) or `warranty_refund` (`A11`). Each records an owed `Refund` when its amount is positive. The paid amount is `price_snapshot − discount_share`. Unreplaceable `details_failed`/`subscription_mismatch` chains (and undated covered items) owe the full paid amount; `stopped_early` owes unused Tehran calendar days from claim filing through `first_expires_on` inclusive over total days from first delivery through `first_expires_on` (10 of 30 days used: `96,667 × 20 ÷ 30 = 64,445` toman, half-up). Discount redemptions release only when every discounted item ends undelivered.

`payments.services.execute_refunds` records a completed manual transfer across selected owed `Refund` rows for an exact whole-toman total, card/Sheba `destination_last4`, `bank_ref` and Tehran `executed_at`, transitioning each item to `REFUNDED` (`A12`) under SQL triggers. A transfer dated before its cancellation needs confirming. Daily Tehran reconciliation totals verified payments, newly owed refunds and executed transfers. A bank reference on another order warns there and before saving.

## Support ownership matching

Each order stores an encrypted 12-character `OrderSupportIdentifier` (excluding `0/O/1/I/L`), shown on its signed-in buyer's order page (`no-store`, `Content-Encoding: identity`), where only they rotate it. Staff compare a customer's code in a permission-checked form that answers only match, mismatch or key-unavailable and grants nothing.

## History, notifications and customer delivery access

`OrderItemEvent` drives the full staff history and the customer/tracking timeline (without retention wipes and holiday rows). Commit callbacks and minute discovery enqueue `purchase_confirmation`, `payment_confirmed`, `payment_undone`, `input_requested`, `input_reminder`, `input_final_warning`, `delivery_completed`, `customer_claim` (operator email), `replacement_rejected`, `supply_delayed`, `item_cancelled` (outdated ones are dropped), `item_refunded` and `renewal_reminder` ([ADR-0010](decisions/0010-event-log-and-notification-outbox.md)).

**Customer delivery access:** Order pages render only field titles and masks until a code confirms the browser session for 10 minutes (`apps/orders/proof.py`). `web` sends the 6-digit code synchronously to the order's email (`OrderEmailRecovery` overrides `placement_email` when recovered) or by SMS to `placement_phone` — **SMS only while the account's current `User.phone` still matches a non-empty `order.placement_phone`** ([ADR-0031](decisions/0031-sign-in-by-phone.md)). Reveal requires `DELIVERED` or `REPLACEMENT_REQUESTED`, uses POST, logs a `customer` `CredentialAccessLog` row before decrypting, and disables caching and compression. If an order's email is lost, `manage.py recover_order_email <order_number> --operator-id <id> --email <addr>` (`--confirm` on step two) challenges the unchanged pre-order Telegram link before recording an `OrderEmailRecovery` row.
