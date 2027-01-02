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
| Telegram Bot API | Reached outbound by `worker` for bot commands, queued login codes, order updates and operator cards. |
| GlitchTip | Scrubbed `sentry-sdk` error tracking when `SENTRY_DSN` is set; today a crash goes to Telegram ([ADR-0015](decisions/0015-error-tracking-glitchtip.md)). |

Production runs one image per commit (`deploy/compose.yaml`): [development](development.md#production-image) and [deploy](runbooks/deploy.md). Encrypted copies go to a second company; an outside monitor hears whether all is well ([ADR-0038](decisions/0038-copies-alarms-and-archive.md)). A relay abroad carries Telegram and the suppliers ([ADR-0039](decisions/0039-the-server-and-its-relay.md)).

## Applications and boundaries

Apps live under `apps/`, layered from `core` (which imports no domain app; enforced by `test_module_boundaries.py`) toward checkout and messaging ([ADR-0002](decisions/0002-module-boundaries-and-service-layer.md)):

```text
core  →  accounts, catalog, cms  →  cart, orders  →  payments  →  notifications
```

| App | Owns |
|---|---|
| `core` | Fernet `EncryptedTextField`, templated email and `MailAttempt` / `MailCycleReading` accounting, SMS client, rate limiter, Persian/panel formatting, restricted Markdown, support metadata, middleware, errors, `/healthz` and the custom admin site. |
| `accounts` | Phone-identified `User`, sign-in by code for customers and by password for staff, Telegram linking and account views. |
| `catalog` | Categories, products, plans, specs, prose sections, FAQs, home banners, `effective_price`, search, publishing rules, panel previews, read-only supplier directory, plans that take their cost and stock from linked suppliers (`PlanSupplierLink`, `PlanWatchState`, [ADR-0035](decisions/0035-plan-follows-its-suppliers.md)), and the operator `SupplierAlert` outbox. |
| `cms` | Five legal and information pages with protected draft previews ([ADR-0030](decisions/0030-legal-page-drafts.md)). |
| `cart` | Guest (30-day session) and account carts, sign-in merge and plan availability endpoint. |
| `orders` | Orders, items and their history, deliveries, customer input, warranty claims, reviews, renewals, holidays, discount codes, support identifiers, delivery-proof codes, order/invoice/tracking pages and the Telegram order panel. |
| `payments` | Checkout coordination, `Payment` and `Refund` ledgers, manual payments and refund transfers, unmatched money and daily Tehran reconciliation. The online gateway is not built yet. |
| `notifications` | Durable email/Telegram outbox, its discovery and routing, and renewal reminders. |

`orders.services.place_order` accepts plain `OrderLine` values bridged from the cart by `payments.services.checkout` ([ADR-0018](decisions/0018-shopping-cart-and-guest-checkout.md)), and `cart` and `orders` link renewals (`CartItem.renews`, `cart.services.renewable`). Some earlier apps read later ones: `accounts` and `catalog` read `orders`; `orders` reads `payments.models`.

## Inside an application

`models.py` holds schema and constraints; `services.py` every state-changing write inside a locking transaction (keyword-only in `orders` and `payments`); `selectors.py` scopes customer reads by owner in SQL; `views.py` stays thin (scope ownership, validate with a form, call at most one write service on POST, render or redirect, set privacy headers). Customer forms submit plan IDs, quantities and discount codes; the server computes prices and totals.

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
| `notifications.tasks.send_order_notifications` | every minute (+ on commit) | Discovers confirmations and claims, drops superseded delay notices, releases 15-minute email fallbacks, sends due rows. |
| `accounts.tasks.poll_telegram` | continuous (+ minute restart) | 55-second Bot API long-poll; `send_telegram_code` and `delete_login_message` run as queued tasks. |
| `orders.tasks.sweep_unpaid_orders` | every minute | Expires up to 100 overdue unpaid orders, one transaction each; updates `UnpaidExpirySweep`. |
| `orders.tasks.report_many_openings` | every minute | Alerts the operator when one account opens the delivered accounts of ten orders in an hour, or the customers' own words and details of forty. |
| `orders.tasks.deliver_operator_events` | every minute (+ on commit) | Sends due `OperatorEvent` cards to the operator's channel; reports each finished Tehran day at 00:05. |
| `core.tasks.read_mail_cycle` | every 5 minutes | Polls SMTP2GO's cycle usage into `MailCycleReading`. |
| `orders.tasks.climb_input_ladder` | hourly (acts 10:00–20:00 Tehran) | Sends 48h and day-14 missing-input reminders, cancels at 19:00 on day 21. |
| `notifications.tasks.remind_renewals` | daily 06:30 (10:00 Tehran) | Queues one renewal reminder 7–3 days before expiry, one that day. |
| `cart.tasks.clean_guest_carts` | daily 03:00 | Purges guest carts idle over 30 days. |
| `core.tasks.clean_expired_sessions` / `clean_mail_attempts` | daily 03:10 / 03:15 | Purges expired sessions and >90-day mail rows. |
| `orders.tasks.clean_credential_access_logs` / `clean_delivered_details` | daily 03:20 / 03:25 | Purges >365-day reveal logs; wipes deliveries, inputs and claim text past ADR-0007 retention. |
| `catalog.supplier_queue.run_supplier_watch_tick` (`supplier-worker`) | every minute | Queues due supplier refreshes, settles linked plans' cost and stock, recovers expired alert leases, sends `SupplierAlert` rows to the operator's channel. |
| `catalog.supplier_queue.reconcile_stalled_supplier_jobs` / `clean_supplier_history` (`supplier-worker`) | every minute / daily 03:30 | Recovers dead workers' refresh claims; prunes supplier changes, jobs, sent alerts and delisted unlinked offers after 90 days. |

## Notifications, email and Telegram

Emails are trios in `templates/email/` (`<name>.{subject.txt,txt,html}`) registered in `EMAIL_PREVIEWS` (`apps/core/views.py`). `core.MailAttempt` logs each recipient on a separate DB connection by keyed address hash and brakes ordinary mail against the higher of local and SMTP2GO usage, keeping a security reserve.

`notifications.Notification` stores frozen content-free messages ([ADR-0008](decisions/0008-content-free-messages-and-magic-link.md), [ADR-0010](decisions/0010-event-log-and-notification-outbox.md)) retried for ten days. Linked buyers hear on Telegram first, by email when that fails for 15 minutes; refunds and purchase confirmations also go by email, given an address. A single-use 10-minute token links a Telegram, confirmed by a button in the bot. `orders.OperatorEvent` keeps operator cards the same way, without typed text, credentials or contact details. Bot tokens never reach a log.

## Security and database invariants

- **Object-level authorization and privacy:** customer queries filter by owner in SQL; services check model permissions again; private pages are `no-store`; logs and error reports lose tracking and bot tokens.
- **Encryption and audit triggers:** `customer_input`, `DeliveryField.value`, `Delivery.note`, `ClaimDetail.text` and `OrderSupportIdentifier.support_token` use Fernet (`FIELD_ENCRYPTION_KEY` + rotation fallbacks); every reveal writes `CredentialAccessLog` before decrypting. PostgreSQL triggers keep every `OrderItemEvent` and money row, cap refunds at the verified payment, and allow `REFUNDED` only with an executed `Refund`.
- **Content Security Policy and the panel's preview:** `core.middleware.ContentSecurityPolicy` lets shop answers, error pages included, load only this host's files, `data:` images and style attributes; `/styleguide/`, `/dev/emails/` and the panel go without. Panel previews are sandboxed to `allow-scripts`, so static files send `Access-Control-Allow-Origin: *` for fonts.
- **Safe HTML, uploads and startup checks:** `test_safe_markup.py` restricts `mark_safe` to three audited helpers; `ReencodedImageField` and banner uploads are redrawn by Pillow under random names; `RejectNul` 404s NUL bytes.

Deliberate exclusions: [ADR-0014](decisions/0014-deliberate-simplifications.md).
