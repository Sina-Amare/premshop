# Architecture

PremShop is a Django modular monolith rendering Persian, right-to-left pages on the server. One codebase runs as two processes — `web` and a Huey `worker` — sharing PostgreSQL and Redis behind nginx. Related references: [order lifecycle](order-lifecycle.md), [design language](design-language.md), [Persian voice](persian-voice.md), [development](development.md), [runbooks](runbooks/deploy.md) and [decision records](decisions/README.md).

- [System context](#system-context)
- [Applications and boundaries](#applications-and-boundaries)
- [Inside an application](#inside-an-application)
- [Single entry points](#single-entry-points)
- [Request flows](#request-flows)
- [Background jobs](#background-jobs)
- [Notifications, email and Telegram](#notifications-email-and-telegram)
- [Security and database invariants](#security-and-database-invariants)
- [Cross-cutting conventions](#cross-cutting-conventions)

## System context

```mermaid
flowchart LR
  customer([Customer]) -->|HTTPS| nginx
  operator([Operator]) -->|HTTPS, panel path| nginx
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
| `nginx` | Terminates TLS, serves hashed `/static/` assets, forwards application traffic to `web`, serves a static 503 maintenance page while `web` is down, and overwrites `X-Real-IP`. |
| `web` | Non-root Django under gunicorn: storefront, customer account and order pages, synchronous sign-in and delivery-proof SMS/email sends, and the operator panel. |
| `worker` | Single two-thread Huey consumer (`manage.py run_huey`): one thread keeps the Telegram long-poll open and the other runs scheduled sweeps, outbox deliveries and cleanups. |
| PostgreSQL | System of record, enforcing row-lock ordering, `CheckConstraint` / partial `UniqueConstraint` rules, and SQL triggers on item history and refunds. |
| Redis | Sign-in and delivery-proof hashes, rate-limit counters and Huey's queue. Sign-in fails closed (503) if Redis is unreachable. |
| SMS.ir | Sends sign-in and delivery-proof SMS codes directly from `web` (`core.sms`). |
| SMTP2GO | Transactional SMTP relay and monthly quota API ([ADR-0022](decisions/0022-transactional-email.md)). |
| Telegram Bot API | Reached outbound by `worker` for long-polling commands/callbacks, queued login codes and linked order updates. |
| GlitchTip | Scrubbed `sentry-sdk` error tracking when `SENTRY_DSN` is set ([ADR-0015](decisions/0015-error-tracking-glitchtip.md)). |

Production runs one Docker image per commit (`deploy/compose.yaml`); see [development](development.md#production-image) and [deploy](runbooks/deploy.md).

## Applications and boundaries

Every app lives under `apps/`, layered from shared infrastructure (`core`, which imports no domain app; enforced by `test_module_boundaries.py`) toward checkout and messaging ([ADR-0002](decisions/0002-module-boundaries-and-service-layer.md)):

```text
core  →  accounts, catalog, cms  →  cart, orders  →  payments  →  notifications
```

| App | Owns |
|---|---|
| `core` | Fernet `EncryptedTextField`, templated email and `MailAttempt` / `MailCycleReading` accounting, SMS client, rate limiter, Persian/panel formatting, restricted Markdown, support metadata, middleware, error views, `/healthz` and the custom admin site. |
| `accounts` | Custom phone-identified `User`, SMS and linked-Telegram code sign-in, isolated staff password sign-in, Telegram account linking and account views. |
| `catalog` | Categories (with secondary memberships and tones), products, plans, specs, prose sections, FAQs, home banners, `effective_price`, trigram/normalised search, publishing rules, SEO, panel previews, read-only supplier directory, plans that take their cost and stock from linked suppliers (`PlanSupplierLink`, `PlanWatchState`, [ADR-0035](decisions/0035-plan-follows-its-suppliers.md)), and the operator `SupplierAlert` outbox. |
| `cms` | Five legal and information pages with protected draft previews ([ADR-0030](decisions/0030-legal-page-drafts.md)). |
| `cart` | Guest (30-day session) and account carts, sign-in merge and plan availability endpoint. |
| `orders` | Orders, items, immutable `OrderItemEvent` history, deliveries, customer input, warranty claims (`ClaimDetail`), reviews, renewals, holidays, discount codes/redemptions, support identifiers, delivery-proof codes, order/invoice/tracking pages and the Telegram order panel. |
| `payments` | Checkout coordination, `Payment` and `Refund` ledgers, operator manual payment confirmation, manual refund execution and daily Tehran reconciliation. Online gateway initiation/callback verification is not built yet. |
| `notifications` | Durable email/Telegram outbox, purchase-confirmation and claim discovery, Telegram-first customer routing with 15-minute email fallback, and renewal reminders. |

`orders.services.place_order` accepts plain `OrderLine` values bridged from the cart by `payments.services.checkout` ([ADR-0018](decisions/0018-shopping-cart-and-guest-checkout.md)), while `cart` and `orders` link renewals (`CartItem.renews`, `cart.services.renewable`). Cross-app reads also connect `accounts` → `orders.selectors` (current order on `/account/`), `catalog` → `orders` (published reviews and panel queue counts), `orders` → `payments.models` (`Payment` and `Refund` state), and `orders.telegram_panel` registering with `accounts` at startup.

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

- **Storefront (`/`, `/c/<slug>/`, `/p/<slug>/`, `/search/`, `/faq/`, `/<slug>/`):** Assembled from structured product fields, six section templates, published buyer reviews and product FAQs, with fixed query budgets (10 on `/`, 6 on `/c/<slug>/`, 11 on `/p/<slug>/`), sitemap and `robots.txt` (`config/seo.py`), and staff-only `no-store` draft previews.
- **Sign-in (`/login/`) and split sessions:** Unified mobile login/registration via 6-digit SMS code (300/day shop budget, per-number and per-IP limits) or queued linked-Telegram code ([ADR-0031](decisions/0031-sign-in-by-phone.md)). Codes live hashed in Redis for 10 minutes and spend atomically on delete. Staff use passwords on a separate panel session cookie scoped to the panel path; storefront requests strip any staff session ([ADR-0033](decisions/0033-panel-and-shop-sessions.md)).
- **Cart (`/cart/`) and checkout (`/checkout/`):** Guest carts merge into account carts on `user_logged_in`, capping quantities at plan limits without holding stock. Checkout supports inline sign-in, issues a 15-minute signed quote, and places orders idempotently via `checkout_id` + `submission_digest`, locking buyer, cart, stock and discount code in one transaction (`PENDING_PAYMENT`, 24-hour expiry, one live unpaid order per buyer; refused while a holiday is open).
- **Customer pages (`/account/`, `/account/orders/<number>/`, `/track/<token>/`):** Owner-scoped order groups, unpaid cancellation, HTML/PNG invoice, support identifier management, customer input submission, email/SMS code-gated credential reveal, warranty claims, single review submission per delivered item, same-plan renewal into the cart, and rate-limited `no-store`/`no-referrer` public tracking.
- **Operator panel (`ADMIN_PATH`, `/admin/` in dev):** Persian RTL `django-unfold` with an English switch ([ADR-0034](decisions/0034-panel-organised-by-task.md)): catalogue/banner/legal editors with previews, searched order queues (unpaid, queued, waiting, claims, renewals, owed refunds, all), logged reveals, manual payment and refund recording, daily reconciliation, review moderation and the holiday switch.

## Background jobs

All Huey crontabs run in UTC (`flush_locks` clears stale Redis locks on startup):

| Task | Schedule | Purpose |
|---|---|---|
| `notifications.tasks.send_order_notifications` | every minute (+ on commit) | Discovers confirmations and customer claims, drops superseded delay notices, releases 15-minute email fallbacks, sends due email/Telegram rows. |
| `accounts.tasks.poll_telegram` | continuous (+ minute restart) | 55-second Bot API long-poll; `send_telegram_code` and `delete_login_message` run as queued tasks. |
| `orders.tasks.sweep_unpaid_orders` | every minute | Expires up to 100 overdue unpaid orders in isolated transactions and updates `UnpaidExpirySweep`. |
| `core.tasks.read_mail_cycle` | every 5 minutes | Polls SMTP2GO's billing-cycle usage into `MailCycleReading`. |
| `orders.tasks.climb_input_ladder` | hourly (acts 10:00–22:00 Tehran) | Sends 48h and day-14 missing-input reminders and cancels at 21:00 on day 21. |
| `notifications.tasks.remind_renewals` | daily 06:30 (10:00 Tehran) | Queues renewal reminders 7 days before expiry and on the final day. |
| `cart.tasks.clean_guest_carts` | daily 03:00 | Purges guest carts idle over 30 days. |
| `core.tasks.clean_expired_sessions` / `clean_mail_attempts` | daily 03:10 / 03:15 | Purges expired sessions and >90-day mail attempt/cycle rows. |
| `orders.tasks.clean_credential_access_logs` / `clean_delivered_details` | daily 03:20 / 03:25 | Purges >365-day reveal logs and wipes encrypted deliveries, inputs and claim text past ADR-0007 retention. |
| `catalog.supplier_queue.run_supplier_watch_tick` (`supplier-worker`) | every minute | Queues due refreshes of linked suppliers, settles the cost and stock of every linked plan, recovers expired alert leases and delivers `SupplierAlert` rows to the operator Telegram channel. |
| `catalog.supplier_queue.reconcile_stalled_supplier_jobs` / `clean_supplier_history` (`supplier-worker`) | every minute / daily 03:30 | Recovers dead-worker supplier refresh claims and prunes >90-day supplier change, job, and terminal alert history. |

## Notifications, email and Telegram

Every email template is a trio in `templates/email/` (`<name>.{subject.txt,txt,html}`) registered in `EMAIL_PREVIEWS` (`apps/core/views.py`, previewed at `/dev/emails/` in `DEBUG`). `core.MailAttempt` logs each recipient submission on a separate DB connection using a keyed address hash and brakes ordinary mail against the higher of local and SMTP2GO usage while holding a security reserve.

`notifications.Notification` stores frozen content-free messages ([ADR-0008](decisions/0008-content-free-messages-and-magic-link.md), [ADR-0010](decisions/0010-event-log-and-notification-outbox.md)) with a 6-step retry ladder. Linked buyers receive order updates on Telegram first (re-checking `telegram_id` under a user lock before send) while holding the email row for 15 minutes; refunds and purchase confirmations always email when an address exists. Telegram linking uses a 10-minute single-use cache token confirmed by button press in the bot; rich RTL bot screens share a single editable panel message per chat and redact bot tokens from exceptions and logs.

## Security and database invariants

- **Object-level authorization and privacy:** SQL owner filters on every customer query; model permissions re-checked in services; `private, no-store` (plus `Content-Encoding: identity` on reveal/support-token responses) and log/Sentry URL scrubbing for tracking and bot tokens.
- **Encryption and audit triggers:** `customer_input`, `DeliveryField.value`, `Delivery.note`, `ClaimDetail.text` and `OrderSupportIdentifier.support_token` use Fernet (`FIELD_ENCRYPTION_KEY` + rotation fallbacks); every reveal writes `CredentialAccessLog` before decrypting. In PostgreSQL, trigger `orders_event_immutable` blocks `UPDATE`/`DELETE` on `OrderItemEvent`, and `payments_refund` triggers block deleting refunds, editing executed refunds, exceeding verified payment totals or setting `REFUNDED` without an executed `Refund` row.
- **Content Security Policy and the panel's preview:** `core.middleware.ContentSecurityPolicy` sends every shop answer, error pages included, a policy that runs and loads only this host's files, with `data:` images and the style attributes the home orbit and product colours still write; the panel, `/styleguide/` and `/dev/emails/` go without. The panel's live preview runs in a frame sandboxed to `allow-scripts` alone, an opaque origin that cannot reach the panel's page or session, so static files answer with `Access-Control-Allow-Origin: *` for its fonts (nginx in production, `core.staticfiles` under `runserver` and in tests).
- **Safe HTML, uploads and startup checks:** `test_safe_markup.py` restricts `mark_safe` to three audited helpers; `ReencodedImageField` and banner uploads decode with Pillow and write fresh images under random names; `RejectNul` 404s NUL bytes early; `config/settings/prod.py` refuses startup without valid hosts, HTTPS `SITE_URL`, SMTP settings and distinct encryption keys.

## Cross-cutting conventions

Settings split across `config/settings/{base,dev,prod}.py` (every variable documented in `.env.example`, enforced by test). Absolute URLs build from `SITE_URL`; titles append « | PremShop» once in `base.html`; styles compile Tailwind v4 from `static/css/input.css` over `templates/` without utility classes in markup; customer UI is Persian while code and logs stay English, isolating dynamic Latin values in `<bdi>` or U+2068/U+2069. Deliberate exclusions and their flip conditions live in [ADR-0014](decisions/0014-deliberate-simplifications.md).
