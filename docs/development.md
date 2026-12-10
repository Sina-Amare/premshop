# Development

How to set up, run, test and build PremShop locally. System structure lives in [architecture](architecture.md); production procedures live in the [runbooks](runbooks/deploy.md).

- [Prerequisites and setup](#prerequisites-and-setup)
- [Configuration and encryption keys](#configuration-and-encryption-keys)
- [Running locally](#running-locally)
- [Sample data and commands](#sample-data-and-commands)
- [Quality gate and CI](#quality-gate-and-ci)
- [Tests](#tests)
- [Front-end assets](#front-end-assets)
- [Translations and documentation](#translations-and-documentation)
- [Production image](#production-image)
- [Troubleshooting](#troubleshooting)

## Prerequisites and setup

Requires **Python 3.14** (`.python-version`), **uv**, **Node.js 20+**, **PostgreSQL 15**, **Redis 7**, and **Docker** (inside WSL on Windows for Redis and production-image checks). Tests always run on PostgreSQL, never SQLite.

```bash
cp .env.example .env                           # fill SECRET_KEY, DATABASE_URL, FIELD_ENCRYPTION_KEY and EMAIL_*
uv sync
npm ci && npm run css
uv run python -m playwright install chromium
uv run python manage.py migrate
uv run python manage.py seed_catalog           # 12 sample products for development
uv run python manage.py runserver              # http://127.0.0.1:8000
```

Every command runs through `uv run`, which uses the project's `.venv` whatever `python` on the path points at; on Windows that is often a global interpreter without Django.

## Configuration and encryption keys

Settings live in `config/settings/{base,dev,prod}.py`, reading environment variables first and falling back to `.env` via `setdefault`. `manage.py` and `pytest` default to `dev`; `wsgi` and `asgi` default to `prod`, which fails startup if required hosts, TLS `SITE_URL`, SMTP credentials or distinct encryption keys are missing. Every environment variable is documented in `.env.example`, and a test fails if any setting lacks an entry there.

Every placed order encrypts its support identifier (and any activation input, delivery or claim text) with Fernet, so generate `FIELD_ENCRYPTION_KEY` before placing local orders and keep it separate from `SECRET_KEY`:

```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

To rotate keys, move the retiring key to `FIELD_ENCRYPTION_KEY_FALLBACKS`, set the new `FIELD_ENCRYPTION_KEY`, and run `uv run python manage.py reencrypt_fields --batch-size 200`, which is safe to repeat. `uv run python manage.py verify_decrypt` prints the current key's fingerprint and per-column counts, never a secret, but it also accepts values under a fallback key, so prove the rotation with the fallback removed: `FIELD_ENCRYPTION_KEY_FALLBACKS= uv run python manage.py verify_decrypt`. Keep the retired key in offline escrow while any retained backup still holds values under it.

## Running locally

| Process | Command | Notes |
|---|---|---|
| Web | `uv run python manage.py runserver` | Serves `http://127.0.0.1:8000`; requires Redis for sign-in and rate limits. |
| Worker | `uv run python manage.py run_huey` | Run one consumer per database in a second terminal; stop with Ctrl+C. |
| Redis (Windows WSL) | `wsl -d Ubuntu-24.04 -u root -e bash -lc 'service docker start && docker start premshop-redis'` | Container stops when WSL idles. |

`/healthz` checks PostgreSQL and Redis connectivity and reports `GIT_COMMIT`. With `DEBUG=true`, `/dev/emails/` previews all templated emails and `/styleguide/` renders typography and bidirectional regression specimens (both 404 when `DEBUG=false`).

## Sample data and commands

`manage.py seed_catalog` idempotently seeds seven categories and 12 sample products (`--reset` wipes and recreates them; `--no-images` skips SVG marks; `--extended` adds 14 more only when `DEBUG` and `DEMO_CATALOG` are true on database `premshop_ui_review`). Local orders placed with real SMTP credentials send real emails — always test with your own address.

| Command | Purpose |
|---|---|
| `uv run python scripts/check.py` | Full local gate mirroring CI except Docker (`--no-audit` skips `pip-audit`; `--verbose` streams output). |
| `uv run python scripts/check.py --docs` | Fast check when only `docs/` or `*.md` changed: runs the five pure-file doc guards, else falls back to the full gate. |
| `uv run python -m pytest apps/orders -q -n auto` | Parallel tests for one app (drop `-n auto` for a single test or small `-k` filter). |
| `uv run python -m pytest -m "not browser" -q -n auto` | Full non-browser suite (`REQUIRE_BROWSER=1` turns skipped browser runs into failures). |
| `uv run python scripts/ci.py` | Polls GitHub Actions for `HEAD` until settled and prints one verdict line per workflow. |
| `uv run python scripts/review_branch.py <branch>` | Flags migrations, money/auth edits, test assertion changes, query budgets and diff size thresholds. |
| `npm run css` / `npm run css:watch` | Build `static/css/app.css` once or watch `templates/` and stylesheets. |
| `uv run python scripts/compile_messages.py` | Compile `locale/{fa,en}/LC_MESSAGES/django.po` and reject malformed entries. |
| `uv run python scripts/subset_fonts.py` | Re-subset Estedad and Vazirmatn (`uv pip install fonttools brotli` first). |
| `uv run python manage.py render_share_images` | Render `static/img/share.png`, `--products` cards and favicons via Chromium. |

## Quality gate and CI

`.github/workflows/ci.yml` and `scripts/check.py` stay in lockstep across `ruff check .`, `black --check .`, `mypy apps config`, the five pure-file documentation guards (run inside CI's unconditional `lint` job so Markdown-only pull requests are still checked when `changes` skips PostgreSQL/Chromium), `npm run css`, `manage.py makemigrations --check --dry-run`, `pytest -q -n auto` (`REQUIRE_BROWSER=1`), `pip-audit --skip-editable` and `bandit -q -r apps config -x "*/tests/*"` (suppress Bandit only with `# nosec B###` and a reason). `.github/workflows/codeql.yml` runs required data-flow analysis on every PR and push to `main`.

`main` is protected: changes merge via pull requests with green, up-to-date checks. Never pipe `gh run watch --exit-status` into `tail`, which masks a non-zero exit code; use `uv run python scripts/ci.py`.

## Tests

- **Isolation and parallelism:** `apps/conftest.py` swaps in an in-memory cache and fast password hasher; `pytest-xdist` (`-n auto`) gives each worker its own PostgreSQL database (`test_premshop_gwN`), live server port and Chromium instance. Write temporary files only to `tmp_path`, use `time-machine` for clocks, and wait on observable DOM state rather than fixed sleeps in Playwright (`browser` marker).
- **Sessions, accessibility and copy:** `force_login` logs staff into the isolated panel session only (`apps/core/tests/test_panel_session.py` provides helpers) and customers into the storefront session. `test_accessibility_browser.py` and `test_admin_browser.py` enforce zero serious/critical WCAG 2.2 AA axe-core violations plus field/focus contrast at 390 and 1280px. Query-budget tests cap storefront queries, `test_query_growth.py` holds every page's count steady as products and orders grow, `test_written_voice.py` guards repository prose, and copy guards enforce [Persian voice](persian-voice.md).

## Front-end assets

- **CSS and fonts:** Tailwind v4 compiles git-ignored `static/css/app.css` from `static/css/input.css` (scanning `templates/` outside `admin/` and `unfold/`) alongside `storefront.css`, `orders.css`, `admin.css` and `admin-experience.css`. Self-hosted Estedad and Vazirmatn are subset to 129 KB (`scripts/subset_fonts.py`), keeping Latin glyphs and Arabic joining/`locl` features — always check `/styleguide/` after subsetting.
- **Marks, share art and compression:** Product SVG marks live in `apps/catalog/marks/` (`SOURCES.md`) so pages never depend on foreign CDNs; `GZipMiddleware` and nginx serve hashed static files immutable for one year while keeping secret-bearing responses uncompressed.

## Translations and documentation

Panel strings are written in Persian with `gettext_lazy`, translated to English in `locale/en/` and refined in `locale/fa/`, compiled by `scripts/compile_messages.py` and checked by `test_panel_translations.py`. Public docs listed in the [README](../README.md#documentation) state each fact once, describe only built code, leave ADRs append-only ([decisions](decisions/README.md)), and pass `test_public_docs.py`, `test_doc_links.py`, `test_owner_lines.py`, `test_runbooks.py` and `test_written_voice.py`.

## Production image

The `Dockerfile` builds CSS, installs locked non-dev dependencies, collects hashed static files, runs gunicorn non-root and stamps `GIT_COMMIT` under an allowlist `.dockerignore`. Check the image locally inside WSL (`Ubuntu-24.04`) with `COMMIT=$(git rev-parse HEAD)`:

```bash
docker build --build-arg GIT_COMMIT="$COMMIT" --tag "premshop:$COMMIT" .
bash deploy/smoke.sh "premshop:$COMMIT" "$COMMIT"
bash deploy/rehearse.sh "premshop:$COMMIT" "$COMMIT"
```

`deploy/smoke.sh` verifies HTTPS routing, `/healthz`, hashed CSS, `ADMIN_PATH` vs. `/admin/` 404, proxy-header rate limiting, Redis auth, worker health, token log redaction and the 503 maintenance page on ephemeral ports `8443`/`8080`. `deploy/rehearse.sh` exercises `scripts/deploy.py` on `8543`/`8180` across initial deploy, automatic rollback on broken health, refused `db`/`redis` mutations, nginx reload, rollback, encrypted restore verification and `--allow-empty` refusal. Production stacks pass one external `--env-file` (`PREMSHOP_ENV_FILE`, hex DB/Redis passwords, `PREMSHOP_IMAGE`, `PREMSHOP_TLS_DIR` and `prod.py` variables).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Sign-in shows «ورود فعلاً ممکن نیست» | Redis is stopped; start `premshop-redis` ([Running locally](#running-locally)). |
| New template class has no visual effect | Rebuild git-ignored `static/css/app.css` with `npm run css`. |
| `uv sync` fails mid-install on Windows | Stop running Python processes holding `.pyd` extensions, then `uv sync --frozen`. |
| Garbled Persian or broken quotes in shell | Windows cp1256 console or shell escaping; set `PYTHONIOENCODING=utf-8` (`-Encoding utf8` in PowerShell) and edit Persian files from scripts/editors rather than heredocs. |
| Browser tests skip locally | Install Playwright's browser: `uv run python -m playwright install chromium`. |
