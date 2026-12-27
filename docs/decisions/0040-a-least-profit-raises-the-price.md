# ADR-0040 — A least profit raises the sale price

**Status:** Accepted · 2026-12-26

**Context.** A plan's cost follows its supplier every few minutes, and its sale price was only the operator's to change ([0035](0035-plan-follows-its-suppliers.md)). A cost above the price stopped the sale until somebody typed a new one. The operator would rather go on selling, and knows what a plan has to leave.

**Decision.** A plan can have a least profit, `Plan.min_profit`. Empty is the default and changes nothing.

- **The price goes up by itself.** Where the cost leaves less than the least profit, the sale price becomes the cost plus the least profit, to the next 1,000 toman (`pricing.with_least_profit`). It does not come down with the cost. That is the operator's to do.
- **A price stops no sale.** The plan is sold from the first supplier in the operator's order that has it, whatever that one asks, and closes when none has it.
- **A supplier that has none raises nothing.** Nothing is bought from it, so the price it names is not the plan's cost.
- **A stopgap raises for the time being.** The plan can pass over a supplier that has not said it ran out: its last units are in orders not paid or not sent, it has not answered, its price cannot be counted, or its offer no longer fits the plan. The dearer price is then asked but not written down (`pricing.effective_price`), and ends when that supplier is no longer the one in use: the cost goes back to what it was before (`Plan.cost_before_stopgap`). Otherwise an order nobody pays for could leave the shop dear for good.
- **A promotion keeps the least profit too,** and is never dearer than the plan without it. It goes back to its own price when the cost falls. A discount code still takes its share, and the panel warns of one that loses, as before.
- **The operator hears of every raise:** on Telegram when the shop did it, on the page when they did. Whoever may change a plan reads its least profit, and nobody else.

An order keeps the price it was placed at. Checkout asks again when a price has moved.

**Refused.**

- *A limit past which the sale stops.* It would catch a slip in a supplier's list, and close a sale that still earns.
- *A price that follows the cost both ways.* Customers would see it move up and down.

**Consequences.** A wrong digit in a supplier's list raises the price until the operator, who is told at once, lowers it. Two suppliers far apart in price make the site's price jump when the first runs out.

**Revisit when** a mistake in a list has cost sales, or when the price should follow the cost down as well.

**Amended 2026-12-27 — a stopgap leaves nothing behind, with or without a least profit.** `Plan.cost_before_stopgap` is kept for every plan, and also while a plan is sold out, so a least profit that is emptied and set again, or set for the first time, starts from the plan's own cost. A plan without one now gets that cost back too when the supplier that stood in leaves; it used to keep the dearer one. A price nobody can read still opens no sale that a loss has stopped: the cost that stopped it stands until another can be counted, or the operator sets a price, a cost or a least profit. Nor does it open a plan that ran out, where the plan's own last cost is above what the customer pays. A supplier back at a price nobody can read is taken at its own last one.
