# ADR-0037 — The panel on a host of its own, and a database role that owns nothing

**Status:** Accepted · 2026-12-25

**Context.** The shop is about to run on its first public server. [ADR-0033](0033-panel-and-shop-sessions.md) left the panel's own address for that day, since a cookie path does not separate two pages of one origin. And in `deploy/compose.yaml` the site connected to PostgreSQL as the superuser that owns the tables, with rights that only migrations need.

**Decision.**

*The panel's address.*

- `PANEL_URL` names the panel's scheme and host. Production requires it, over HTTPS and on a host other than `SITE_URL`'s, because a browser keeps one cookie jar for all the ports of a host. Left empty, as in development, the panel answers wherever the shop does.
- Production serves the hosts of those two addresses and no other. `ALLOWED_HOSTS` is worked out from them, and nginx takes its server names from the same two lines (`deploy/nginx/nginx.sh`). `CSRF_TRUSTED_ORIGINS` is not set: Django accepts a form from the host it was sent to, and a list with the shop in it would let a page of the shop send the panel's forms.
- `HostPerSide` (`apps/core/middleware.py`) keeps each side on its host, whatever nginx lets through. A panel address on the shop's host is routed to nowhere, so the answer is the shop's ordinary 404 down to its cookies. A shop address on the panel's host is redirected to the shop and never drawn. The panel's links to shop pages stay relative and work through that redirect.
- The preview of a saved draft is the one page of the shop that the panel's host draws. It carries `Content-Security-Policy: sandbox`, so its scripts run in an origin that is nobody's.
- Links in alerts are built by `panel_url` (`apps/core/panel_links.py`).
- nginx passes the panel's path and `/healthz` on the panel's name, serves the static files and uploads there, and redirects the rest. A name that is not the site's gets no page and no certificate. `www.` before the shop's name leads to the shop.

*The database role.*

- `web`, both workers and every one-off command connect as `premshop_site`. It may select, insert, update and delete rows and use sequences. It owns nothing, so it can neither drop, empty nor alter a table, nor switch off a trigger.
- Migrations run in a service of their own, `migrate`, as the owner, `premshop`. The owner's password reaches no other container of the site.
- `deploy/roles.sql` creates the role, sets both passwords, takes back every grant and gives those above, with default privileges for what later migrations create. `scripts/deploy.py` runs it before every migration of a deploy and a restore, so a new volume, an old one and a restored one end the same.
- A restore leaves out the grants written in the copy, which name a role that a new volume does not have yet.

**Alternatives.** *Another port for the panel:* the cookies stay shared. *One URL configuration per host:* each would need the other's names for its links. *`Forbidden` for a panel address on the shop's host:* it confirms that the address exists. *The role made by the PostgreSQL image's start-up scripts:* they run only on an empty volume, never before a restore and never for a changed password. *The migrations as the site's role, owning the tables:* the owner of a table can switch off its triggers. *Read-only grants on the ledger tables:* the triggers already say which rows may change, and in one place.

**Consequences.** The server needs a DNS record and a certificate for the panel's name as well. A psql session by hand is the owner's, through `docker compose exec db`. A new schema, or a migration that needs a grant beyond rows and sequences, extends `deploy/roles.sql`. `deploy/smoke.sh` tries each side on the other's name, a foreign host name, and what the role is refused (`deploy/site_role.py`); `deploy/rehearse.sh` asks the role again after a restore.

**Revisit when** a second service connects to the database, or the panel should answer only on a private network.
