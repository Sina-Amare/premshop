# ADR-0044 — A supplier kept by hand, and buying from the cheapest

**Status:** Accepted · 2026-12-31

**Context.** A plan is bought from the first supplier in the operator's order that has it ([0035](0035-plan-follows-its-suppliers.md)), and its price goes up with that one's ([0040](0040-a-least-profit-raises-the-price.md)). Two things were missing. The operator also buys from pages whose list the shop cannot read, and a plan closed when the connected suppliers ran out although such a page still had it. And a supplier that suddenly asked far more raised the shop's price, while the next one still asked the old price.

**Decision.**

- **A page can be a supplier.** The operator adds its address, what one unit costs (in dollars or toman) and whether it has any (`supplier_watch.add_hand_link`). It is a link like any other: it has its place, its terms, its cost, its profit. Nothing reads the page, so it never grows old and never runs out until the operator says so. A price in dollars follows the shop's rate.
- **It is an offer in no list.** `SupplierItem.purchase_url` marks it and `is_active` stays false, so no search, count or comparison of the suppliers' offers holds it. It goes away with its link.
- **A plan can be bought from the cheapest** (`Plan.buys_cheapest`, off by default). The suppliers are then taken by their cost, and by the operator's order where it is the same. Everything else stays: who has none is passed over, a stopgap raises the price only for the time being, and without a least profit nothing is sold at a loss.
- **One kept by hand comes last there.** Nobody checks its price, and an old one would win for good.
- **An offer that never fitted the plan is nobody's cheapest.** It waits for the operator's word, as before.
- **The operator is told when a plan goes to another supplier.** For one kept by hand the message is not silent, because its page has to be looked at before buying.

**Refused.**

- *The cheapest for every plan.* The customer is promised the terms of the supplier in use, and the cheapest often has the shortest warranty. That is the operator's to weigh, plan by plan.
- *A margin before a switch.* It would make the choice depend on the last one. Two suppliers close in price can take turns, which moves no price of ours down and tells the operator silently.
- *Reading the page's price.* Such pages change without notice, and a wrong reading would sell at a loss.

**Consequences.** A price typed by hand can be out of date, and then the profit shown is wrong until the operator corrects it. The card says when it was last edited.

**Revisit when** a sale was made from a page that had none, or when suppliers take turns so often that the messages are in the way.
