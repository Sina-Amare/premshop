# ADR-0042 — A supplier can leave

**Status:** Accepted · 2026-12-30 · adds to [ADR-0035](0035-plan-follows-its-suppliers.md)

**Context:** The panel could add a supplier and never delete one. A shop that closed stayed in the list, failed every refresh, and raised alerts nobody could act on.

**Decision:** The panel deletes a supplier with its offers, history and alerts. The page that asks first says what becomes of each of its plans: the next supplier takes over, or the plan is left without one and its stock and cost are the operator's own again.

- **Links go from the last of a plan to the first.** An offer that is leaving is then never used for a moment, and never raises a price ([ADR-0040](0040-a-least-profit-raises-the-price.md)).
- **The connection stays in the server's settings, where the panel cannot reach.** `SupplierSettings.removed_suppliers` notes its key and name, and its list is not read again until the operator puts it back.

**Rejected:** A switch that only pauses a supplier. Unlinking its offers already stops the shop from using them, and a paused row would still be one more thing in the list.

**Consequences:** A supplier put back starts empty: its offers come with the next refresh, and its links are made again by hand.
