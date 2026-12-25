# Architecture

PremShop is a Django modular monolith rendering Persian, right-to-left pages. One codebase runs as `web` and two Huey workers. See also: [order lifecycle](order-lifecycle.md), [design language](design-language.md), [Persian voice](persian-voice.md), [development](development.md), [runbooks](runbooks/deploy.md), [decisions](decisions/README.md).

## System context

```mermaid
flowchart LR
  customer([Customer]) -->|HTTPS| nginx
  operator([Operator]) -->|HTTPS, panel host| nginx
  nginx --> web["web: Django on gunicorn"]
  web --> pg[(PostgreSQL 15)]
  web --> redis[(Redis 7)]
  worker["worker: Huey consumer"] --> pg
  worker --> redis
  web -->|HTTPS| smsir[SMS.ir]
  web -->|SMTP| relay[SMTP2GO]
  worker -->|SMTP & cycle API| relay
  worker -->|HTTPS long polling| telegram[Telegram Bot API]
  web -.->|error reports| glitchtip[GlitchTip]
  worker -.->|error reports| glitchtip
```

| Component | Role |
|---|---|
| `nginx` | Terminates TLS, serves hashed `/static/` assets, shows a static 503 maintenance page while `web` is down, and overwrites `X-Real-IP`. |
| `web` | Non-root Django under gunicorn: the shop, the operator panel, and sign-in and delivery-proof codes sent while the page waits. |
| `worker` | Three-thread Huey consumer (`manage.py run_huey`): one keeps the Telegram long-poll open, the others run the jobs. |
| PostgreSQL | System of record, with check and partial unique constraints, and triggers on item history and refunds. Only migrations connect as the tables' owner ([ADR-0037](decisions/0037-panel-address-and-database-role.md)). |
| Redis | Sign-in and delivery-proof hashes, rate-limit counters and Huey's queue. Sign-in fails closed (503) if Redis is unreachable. |
| SMS.ir | SMS codes, straight from `web` (`core.sms`). |
| SMTP2GO | Transactional SMTP relay and monthly quota API ([ADR-0022](decisions/0022-transactional-email.md)). |
| Telegram Bot API | Reached outbound by `worker` for bot commands, queued login codes and order updates. |
| GlitchTip | Scrubbed `sentry-sdk` error tracking when `SENTRY_DSN` is set ([ADR-0015](decisions/0015-error-tracking-glitchtip.md)). |

Production runs one Docker image per commit (`deploy/compose.yaml`); see [development](development.md#production-image) and [deploy](runbooks/deploy.md). Encrypted copies go to a second company, and an outside monitor hears whether all is well ([ADR-0038](decisions/0038-copies-alarms-and-archive.md)). A relay abroad carries Telegram and the suppliers ([ADR-0039](decisions/0039-the-server-and-its-relay.md)).

## Applications and boundaries

Every app lives under `apps/`, layered from shared infrastructure (`core`, which imports no domain app; enforced by `test_module_boundaries.py`) toward checkout and messaging ([ADR-0002](decisions/0002-module-boundaries-and-service-layer.md)):

```text
core  →  accounts, catalog, cms  →  cart, orders  →  payments  →  notifications
```

| App | Owns |
|---|---|
| `core` | Fernet `EncryptedTextField`, templated email and `MailAttempt` / `MailCycleReading` accounting, SMS client, rate limiter, Persian/panel formatting, restricted Markdown, support metadata, middleware, error views, `/healthz` and the custom admin site. |
| `accounts` | Phone-identified `User`, sign-in by code for customers and by password for staff, Telegram linking and account views. |
| `catalog` | Categories, products, plans, specs, prose sections, FAQs, home banners, `effective_price`, search, publishing rules, panel previews, read-only supplier directory, plans that take their cost and stock from linked suppliers (`PlanSupplierLink`, `PlanWatchState`, [ADR-0035](decisions/0035-plan-follows-its-suppliers.md)), and the operator `SupplierAlert` outbox. |
| `cms` | Five legal and information pages with protected draft previews ([ADR-0030](decisions/0030-legal-page-drafts.md)). |
| `cart` | Guest (30-day session) and account carts, sign-in merge and plan availability endpoint. |
| `orders` | Orders, items and their history, deliveries, customer input, warranty claims, reviews, renewals, holidays, discount codes, support identifiers, delivery-proof codes, order/invoice/tracking pages and the Telegram order panel. |
| `payments` | Checkout coordination, `Payment` and `Refund` ledgers, operator manual payment confirmation, manual refund execution and daily Tehran reconciliation. The online gateway is not built yet. |
| `notifications` | Durable email/Telegram outbox, purchase-confirmation and claim discovery, Telegram-first customer routing with 15-minute email fallback, and renewal reminders. |

`orders.services.place_order` accepts plain `OrderLine` values bridged from the cart by `payments.services.checkout` ([ADR-0018](decisions/0018-shopping-cart-and-guest-checkout.md)), while `cart` and `orders` link renewals (`CartItem.renews`, `cart.services.renewable`). Some earlier apps also read later ones: `accounts` and `catalog` read `orders`, and `orders` reads `payments.models`.

## Inside an application

`models.py` holds schema and constraints; `services.py` holds every state-changing write inside a locking transaction (keyword-only in `orders` and `payments`); `selectors.py` scopes customer reads by owner in SQL; `views.py` stays thin (scope ownership, validate format with a form, call at most one write service on POST, render or redirect, set privacy headers). Customer forms submit plan IDs, quantities and discount codes — prices and totals are always computed on the server.

## Single entry points

| Concern | Path |
|---|---|
| Price shown or charged | `catalog.pricing.effective_price` ([ADR-0021](decisions/0021-promotional-pricing.md)) |
| Saleable products vs. public product pages | `Product.objects.public()` vs. `Product.objects.public_pages()` |
| Product publishing eligibility | `Product.publish_problems()` ([ADR-0028](decisions/0028-product-page-content-model.md)) |
| Search normalisation (index and query) | `catalog.search.normalize_for_search` ([ADR-0025](decisions/0025-catalog-implementation.md)) |
| Outgoing templated email | `core.email.send_templated_email` ([ADR-0023](decisions/0023-email-templates.md)) |
| Operator Markdown to safe HTML | `core.richtext.render_markdown` ([ADR-0027](decisions/0027-operator-text-restricted-markdown.md)) |
| Persian/panel digits, toman and Jalali dates | `core.formatting` (`{% load fa %}`), `core.panel_dates` |
| Whole-toman money columns | `MoneyField()` in `apps/catalog/models.py` |
| Customer support coordinates and site-wide promises | `core.support.details()` and `apps/catalog/promises.py` |

## Request flows

- **Storefront (`/`, `/c/<slug>/`, `/p/<slug>/`, `/search/`, `/faq/`, `/<slug>/`):** Structured product fields, six section templates, published reviews and FAQs, under fixed query budgets (10 on `/`, 6 on `/c/<slug>/`, 11 on `/p/<slug>/`); sitemap and `robots.txt` in `config/seo.py`; draft previews for staff alone.
- **Sign-in (`/login/`) and split sessions:** A 6-digit code by SMS (300 a day for the shop, with limits per number and per IP) or to a linked Telegram ([ADR-0031](decisions/0031-sign-in-by-phone.md)), kept hashed in Redis for 10 minutes. Staff use passwords, on a session cookie of the panel's own ([ADR-0033](decisions/0033-panel-and-shop-sessions.md)).
- **Cart (`/cart/`) and checkout (`/checkout/`):** A guest's cart merges into the account's at sign-in and holds no stock. Checkout signs a 15-minute quote and [places the order once](order-lifecycle.md#placement-unpaid-cancellation-and-expiry).
- **Customer pages (`/account/`, `/account/orders/<number>/`, `/track/<token>/`):** The buyer's own orders, and public tracking by a secret link.
- **Operator panel (`ADMIN_PATH` on `PANEL_URL`'s host, `/admin/` in dev):** Persian `django-unfold` with an English switch ([ADR-0034](decisions/0034-panel-organised-by-task.md)).

## Background jobs

All Huey crontabs run in UTC (`flush_locks` clears stale Redis locks on startup):

| Task | Schedule | Purpose |
|---|---|---|
| `notifications.tasks.send_order_notifications` | every minute (+ on commit) | Discovers confirmations and customer claims, drops superseded delay notices, releases 15-minute email fallbacks, sends due email/Telegram rows. |
| `accounts.tasks.poll_telegram` | continuous (+ minute restart) | 55-second Bot API long-poll; `send_telegram_code` and `delete_login_message` run as queued tasks. |
| `orders.tasks.sweep_unpaid_orders` | every minute | Expires up to 100 overdue unpaid orders in isolated transactions and updates `UnpaidExpirySweep`. |
| `core.tasks.read_mail_cycle` | every 5 minutes | Polls SMTP2GO's billing-cycle usage into `MailCycleReading`. |
| `orders.tasks.climb_input_ladder` | hourly (acts 10:00–22:00 Tehran) | Sends 48h and day-14 missing-input reminders and cancels at 21:00 on day 21. |
| `notifications.tasks.remind_renewals` | daily 06:30 (10:00 Tehran) | Queues one renewal reminder 7–3 days before expiry, one that day. |
| `cart.tasks.clean_guest_carts` | daily 03:00 | Purges guest carts idle over 30 days. |
| `core.tasks.clean_expired_sessions` / `clean_mail_attempts` | daily 03:10 / 03:15 | Purges expired sessions and >90-day mail attempt/cycle rows. |
| `orders.tasks.clean_credential_access_logs` / `clean_delivered_details` | daily 03:20 / 03:25 | Purges >365-day reveal logs and wipes encrypted deliveries, inputs and claim text past ADR-0007 retention. |
| `catalog.supplier_queue.run_supplier_watch_tick` (`supplier-worker`) | every minute | Queues due refreshes of linked suppliers, settles the cost and stock of every linked plan, recovers expired alert leases and delivers `SupplierAlert` rows to the operator Telegram channel. |
| `catalog.supplier_queue.reconcile_stalled_supplier_jobs` / `clean_supplier_history` (`supplier-worker`) | every minute / daily 03:30 | Recovers dead-worker supplier refresh claims and prunes supplier changes, jobs, sent alerts and unlinked offers off their list after 90 days. |

## Notifications, email and Telegram

Every email template is a trio in `templates/email/` (`<name>.{subject.txt,txt,html}`) registered in `EMAIL_PREVIEWS` (`apps/core/views.py`). `core.MailAttempt` logs each recipient submission on a separate DB connection using a keyed address hash and brakes ordinary mail against the higher of local and SMTP2GO usage while holding a security reserve.

`notifications.Notification` stores frozen content-free messages ([ADR-0008](decisions/0008-content-free-messages-and-magic-link.md), [ADR-0010](decisions/0010-event-log-and-notification-outbox.md)) with retries for ten days. A linked buyer hears on Telegram first, and by email when that fails for 15 minutes; refunds and purchase confirmations always go by email too, when there is an address. A single-use token of 10 minutes links a Telegram, confirmed by a button in the bot. Bot tokens never reach a log.

## Security and database invariants

- **Object-level authorization and privacy:** every customer query filters by owner in SQL; services check model permissions again; private pages are `no-store`; logs and error reports lose tracking and bot tokens.
- **Encryption and audit triggers:** `customer_input`, `DeliveryField.value`, `Delivery.note`, `ClaimDetail.text` and `OrderSupportIdentifier.support_token` use Fernet (`FIELD_ENCRYPTION_KEY` + rotation fallbacks); every reveal writes `CredentialAccessLog` before decrypting. In PostgreSQL, trigger `orders_event_immutable` blocks `UPDATE`/`DELETE` on `OrderItemEvent`, and `payments_refund` triggers block deleting refunds, editing executed refunds, exceeding verified payment totals or setting `REFUNDED` without an executed `Refund` row.
- **Content Security Policy and the panel's preview:** `core.middleware.ContentSecurityPolicy` lets every shop answer, error pages included, load only this host's files, `data:` images and style attributes; `/styleguide/`, `/dev/emails/` and the panel go without. The panel's previews are sandboxed to `allow-scripts`, so static files answer with `Access-Control-Allow-Origin: *` for their fonts.
- **Safe HTML, uploads and startup checks:** `test_safe_markup.py` restricts `mark_safe` to three audited helpers; `ReencodedImageField` and banner uploads decode with Pillow and write fresh images under random names; `RejectNul` 404s NUL bytes early.

Deliberate exclusions: [ADR-0014](decisions/0014-deliberate-simplifications.md).
