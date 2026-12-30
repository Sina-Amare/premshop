# ADR-0035 — A plan is sold from its suppliers: their cost and their stock

**Status:** Accepted · 2026-12-23

**Context.** A plan could be linked to suppliers' offers, and nothing followed from it. Its cost stayed the number typed when the plan was made, every move of a supplier's price waited for an approval, and a supplier that had run out was a notice in the panel while the shop went on taking orders. The check was off until somebody switched it on. One person runs the shop, and a customer who pays for what no supplier has is refunded by hand.

**Decision.**

- A linked plan is sold from one supplier at a time: the first in the operator's order that has it, fits it and costs no more than the customer pays. When that one runs out, the next takes over. When it has the offer again, it comes back.
- `Plan.cost_price` is that supplier's price in toman. `Plan.supplier_stock` is what it has left for a new sale: its list, less the plan's own orders that the list cannot know of (those that wait for payment or delivery, and those delivered since it was read) and that the suppliers before it do not cover. Cart and checkout sell the smaller of this and the plan's own stock, and an order takes from both under the plan's lock.
- When no supplier has it, nobody can buy it. The sale starts again on its own.
- When those that have it all cost more than the customer pays, the sale stops too. Saving the sale price with the box for selling at a loss accepts that cost.
- Not knowing is not running out. A list that could not be read, or an offer that does not say how many are left, neither stops a sale nor starts one. A supplier silent for six hours goes behind the others, and one whose price cannot be counted is the last resort.
- Linking is the confirmation. Only a real difference waits for a word: another length, or a delivery the plan does not promise.
- The check is always on, for every linked supplier, at an interval of 5 to 120 minutes. What moves without a new list (an order, a discount's dates) is settled within a minute.
- `supplier_watch.evaluate_plan_supply` decides and `_settle_locked` writes. A new list, a new rate, a link, a saved form and the minute's check all go through them, under the lock order of [ADR-0014](0014-deliberate-simplifications.md).
- The operator hears what was done, in the panel and in Telegram: a supplier changed, the sale stopped, the sale started again. The operator's own actions are answered on the page instead.
- The sale price stays the operator's.

**Amendment — 2026-12-30: a supplier can leave.** The panel deletes a supplier with its offers, history and alerts. The page that asks first says what becomes of each of its plans: the next supplier takes over, or the plan is left without one and its stock and cost are the operator's own again. Its links go from the last of a plan to the first, so an offer that is leaving is never used for a moment and never raises a price ([ADR-0040](0040-a-least-profit-raises-the-price.md)). A connection lives in the server's settings, where the panel cannot reach, so `SupplierSettings.removed_suppliers` notes its key and name: its list is not read again until the operator puts it back.

**Alternatives.** *An approval for every change:* safe against a wrong list, but a price that moved at night sold at a loss until somebody pressed a button. *Always the cheapest supplier:* it saves a little on an order and changes who delivers with every list; the operator's order holds what a price does not say, such as warranty and trust. *Following the cost without a limit:* one wrong digit in a list, or in the rate, would sell everything at a loss. *A sale price that follows the cost:* customers would see prices move several times a day, and a mistake would reach them at once.

**Consequences.** The shop stops and starts sales by itself. Every cost depends on a Tether rate that a person types, so the box shows its age and asks before it saves one far from the last; a wrong rate is wrong for every plan at once. A supplier that claims stock it does not have is still believed. Two plans sold from one offer do not see each other's orders. Offers priced in another currency are counted once that currency has a rate in the same box. This replaces ADR-0014's amendment of 2026-12-21 on approvals and on a check that starts switched off.

**Revisit when** the rate can be read from a source the shop trusts, when a margin should set the sale price, or when orders are placed with suppliers without a person.
