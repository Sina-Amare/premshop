# ADR-0035 — A plan is sold from its suppliers: their cost and their stock

**Status:** Accepted · 2026-12-23

**Context.** A plan could be linked to suppliers' offers, and nothing followed from it. Its cost stayed the number typed when the plan was made, every move of a supplier's price waited for an approval, and a supplier that had run out was only a notice in the panel while orders went on. One person runs the shop, and a customer who pays for what no supplier has is refunded by hand.

**Decision.**

- A linked plan is sold from one supplier at a time: the first in the operator's order that has it, fits it and costs no more than the customer pays. When that one runs out, the next takes over until the first has it again.
- `Plan.cost_price` is that supplier's price in toman. `Plan.supplier_stock` is what it has left for a new sale: its list, less the plan's own orders that the list cannot know of (those that wait for delivery, or for payment for up to two hours, and those delivered since it was read) and that the suppliers before it do not cover. Cart and checkout sell the smaller of this and the plan's own stock, and an order takes from both under the plan's lock.
- When no supplier has it, nobody can buy it. The sale starts again on its own.
- When those that have it all cost more than the customer pays, the sale stops too. Saving the sale price with the box for selling at a loss accepts that cost.
- Not knowing is not running out. A list that could not be read, or an offer that does not say how many are left, neither stops a sale nor starts one. A supplier silent for six hours goes behind the others, and one whose price cannot be counted is the last resort.
- Linking is the confirmation. Only a real difference waits for a word: another length, or a delivery the plan does not promise.
- The check is always on, for every linked supplier, at an interval of 5 to 120 minutes. What moves without a new list (an order, a discount's dates) is settled within a minute.
- `supplier_watch.evaluate_plan_supply` decides and `_settle_locked` writes. A new list, a new rate, a link, a saved form and the minute's check all go through them, under the lock order of [ADR-0014](0014-deliberate-simplifications.md).
- The operator hears what was done, in the panel and in Telegram: a supplier changed, the sale stopped or started again. The operator's own actions are answered on the page.
- The sale price stays the operator's.

**Alternatives.** *An approval for every change:* safe against a wrong list, but a price that moved at night sold at a loss until morning. *Always the cheapest supplier:* it changes who delivers with every list, and a price says nothing of warranty and trust. *Following the cost without a limit:* one wrong digit would sell everything at a loss. *A sale price that follows the cost:* prices would move several times a day, and a mistake would reach customers at once.

**Consequences.** Every cost depends on a typed Tether rate, so the box shows its age and asks before it saves one far from the last. A supplier that claims stock it does not have is still believed. Two plans sold from one offer do not see each other's orders. Offers in another currency count once it has a rate in the same box. This replaces ADR-0014's amendment of 2026-12-21 on approvals and a check that starts off.

**Amendment — 2026-12-24.** An unpaid order holds a supplier's units for two hours, not for the day the customer has to pay, so that orders nobody pays for keep no plan off sale. The shop's own stock and the discount code wait the 24 hours. A later payment counts the units again, and where they are gone the payment page warns first.

**Revisit when** the rate can be read from a source the shop trusts, when a margin should set the sale price, or when orders are placed with suppliers without a person.
