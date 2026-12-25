# ADR-0033 — The panel and the shop keep separate sessions

**Status:** Accepted · 2026-12-03

**Context.** The panel and the shop shared one session cookie, so signing in at the panel signed the operator in on the shop as well. An order placed in that browser belonged to the staff account. Every shop request ran with operator rights: draft previews depended on it, and order services that treat a staff actor as the operator would have done the same from customer pages. Signing out of either side signed out of both. The panel already refused a session that a sign-in code had opened ([ADR-0031](0031-sign-in-by-phone.md)), but nothing kept the panel's session off the shop.

**Decision.**

- The panel's session lives in a cookie of its own, `panel_session`, whose path is the panel's address, so the browser sends it nowhere else. `SessionPerSide` (`apps/core/middleware.py`) chooses the cookie by routing: a request the URL resolver sends to the admin site uses the panel's cookie, and every other request uses the shop's. A shop route placed under the panel's address would still get the shop's session.
- The shop never runs a request as an operator. `AuthenticationPerSide` ends any staff account's session found on the shop's side, whether it was shared before this change or belongs to a customer made staff since, and the request continues as a visitor's. This covers both `request.user` and `request.auser`.
- The panel keeps its own check: only a session opened by its password sign-in opens it (`PanelSite.has_permission`).
- Saved drafts are previewed in the panel. `admin:catalog_product_saved` and `admin:cms_page_saved` render the shop's page for staff with view permission, in Persian whatever the panel's language. A draft's own address is a 404 for everyone, the operator included.
- The style guide becomes a development-only page.

**Alternatives.** *One cookie, with the operator's identity under a second session key:* this rewrites Django's sign-in, and the operator's cookie still travels with every shop request. *The panel on its own subdomain now:* this is the only real wall between the two, but it needs DNS, a certificate and a server block, and none of these exist before deployment. The decision above works on one address and keeps working under a subdomain.

**Consequences.** A cookie path is not a security boundary inside one origin. A script running on a shop page could fetch the panel's pages: the browser would send the panel's cookie with the request, and the script could read the answer. The panel therefore moves to its own subdomain at deployment, so that the browser's same-origin rule separates the two sides. The CSRF cookie stays shared, and a sign-in on either side rotates it, as before. An operator who wants to buy something as a customer uses a second account without staff access. In tests, `force_login` of a staff account signs in at the panel only (`apps/conftest.py`).

**Revisit when** the panel moves to its own subdomain. Its cookie then becomes host-only, and the routing check stays as a second line.

**Amendment — 2026-12-24.** The CSRF cookie is split the same way, as `panel_csrftoken` (`CsrfCookiePerSide`). A sign-in rotates it, and with one cookie for both, a sign-in on the shop refused every form open in the panel. The panel's language switch moved to the panel's own address, so that it carries the panel's token.

**Amendment — 2026-12-25.** The panel has a host of its own in production ([ADR-0037](0037-panel-address-and-database-role.md)). Its cookies name no domain, so the browser keeps them to that host, and the routing check stays as the second line. Development keeps one address.
