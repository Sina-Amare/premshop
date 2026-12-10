# پرم‌شاپ · PremShop

[![CI](https://github.com/Sina-Amare/premshop/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Sina-Amare/premshop/actions/workflows/ci.yml)

An online shop for digital subscriptions and accounts for Iranian customers (premshop.ir). One operator runs it and delivers every order by hand, so the software's job is to take orders accurately, keep customers' account details safe and make every printed promise true. The scope is small; the stakes — real money and other people's credentials — are not.

**Status:** pre-launch. The storefront, phone and linked-Telegram sign-in, persistent cart, checkout, manual payment confirmation, encrypted delivery and code-gated reveal, warranty claims, manual refunds, buyer reviews, renewals, holiday pause and email/Telegram notifications are built. Online payment-gateway integration and production deployment are not built yet.

![PremShop storefront](docs/storefront.png)

## Features

- **Persian right-to-left storefront:** home page with a keyboard- and click-accessible brand showcase, scheduled campaigns, category shelves, structured product pages, published buyer reviews, and search handling Arabic-keyboard spellings, half-spaces, Persian digits and trigram near misses.
- **Single-path server pricing:** every price shown or charged flows through `effective_price`, with live promotion countdowns and row-locked discount codes.
- **Sign-in and isolated sessions:** unified registration and login with a mobile number and six-digit code over SMS or linked Telegram, rate-limited per number, per IP and against a daily SMS budget; staff sign in with a password on a separate panel session cookie.
- **Persistent cart and atomic checkout:** guest and account carts merge on sign-in without reserving stock; checkout claims finite stock, records discount redemptions and freezes product and policy terms in one idempotent transaction, closing cleanly while a holiday is open.
- **Fulfilment, claims, refunds and renewals:** operator-confirmed manual payments start support-window delivery clocks; encrypted activation inputs, multi-generation credential deliveries and buyer claim details decrypt only through logged reveals (customers confirm a 10-minute email or SMS code on their order page); covered cancellations record owed and executed refunds with daily reconciliation; delivered subscriptions offer one-click renewal and reminders.
- **Durable notifications and Telegram bot:** content-free order notices route to linked Telegram accounts first with a 15-minute email fallback and SMTP quota accounting, alongside an interactive RTL order panel in the bot.
- **Operator panel and production image:** Persian `django-unfold` admin (with an English switch using Latin digits), publishing checks, live previews, and one Docker image per commit with CI-rehearsed deploy, rollback and encrypted restore scripts.

## Technology

| Layer | Choice |
|---|---|
| Language and framework | Python 3.14, Django 5.2 LTS |
| Database | PostgreSQL 15 |
| Cache, rate limits and background jobs | Redis 7, Huey |
| Front end | Server-rendered templates, Tailwind CSS 4, progressive-enhancement scripts |
| Operator panel | Django admin with `django-unfold` |
| Security | Fernet field encryption, restricted Markdown via `markdown-it-py` and `nh3` |
| Messaging | SMTP relay (SMTP2GO), SMS.ir, Telegram Bot API |
| Tests and checks | pytest, Playwright, axe-core, ruff, black, mypy, pip-audit, bandit, CodeQL |
| Delivery | Docker, gunicorn, nginx, GitHub Actions |

## Architecture

A modular monolith of eight Django applications layered from shared infrastructure to outbound messaging ([architecture](docs/architecture.md)):

```text
core  →  accounts, catalog, cms  →  cart, orders  →  payments  →  notifications
```

## Getting started

Prerequisites: Python 3.14, [uv](https://docs.astral.sh/uv/), Node.js 20+, PostgreSQL 15 and Redis 7. Full setup and troubleshooting: [development](docs/development.md).

```bash
cp .env.example .env                     # fill SECRET_KEY, DATABASE_URL, FIELD_ENCRYPTION_KEY and EMAIL_*
uv sync
npm ci && npm run css
uv run python manage.py migrate
uv run python manage.py seed_catalog     # 12 sample products for local development
uv run python manage.py runserver        # http://127.0.0.1:8000
uv run python manage.py run_huey         # background worker, in a second terminal
```

## Testing

```bash
uv run python scripts/check.py           # full local gate mirroring CI (except Docker image jobs)
uv run python scripts/check.py --docs    # fast documentation guards for Markdown-only changes
uv run python -m pytest apps/orders -q   # one application's tests
```

## Documentation

| Document | Covers |
|---|---|
| [Architecture](docs/architecture.md) | System context, app boundaries, single entry points, flows, jobs, messaging and security |
| [Order lifecycle](docs/order-lifecycle.md) | Item statuses, `A1`–`A12` transition matrix, locking, clocks, delivery, claims and refunds |
| [Development](docs/development.md) | Setup, key rotation, local services, commands, quality gate, assets, Docker image and traps |
| [Design language](docs/design-language.md) | Quality floor, colour and status tones, Persian typography, layout, motion and owner decisions |
| [Persian voice](docs/persian-voice.md) | Writing method, owner rewrites, register rules, glossary and editorial review guide |
| [Runbooks](docs/runbooks/deploy.md) | Numbered procedures for deploy, rollback and restore |
| [Decision records](docs/decisions/README.md) | Append-only architecture decision records (`0001`–`0033`) |

## Repository layout

```text
apps/        Django applications
config/      settings, URLs, SEO, WSGI and ASGI
templates/   storefront, panel and email templates
static/      stylesheets, scripts, subsetted fonts and share art
locale/      operator panel translations (fa, en)
deploy/      Compose stack, nginx config, smoke and rehearsal scripts
scripts/     quality gate, CI reader, branch review and deploy tooling
docs/        engineering reference, runbooks and decision records
```
