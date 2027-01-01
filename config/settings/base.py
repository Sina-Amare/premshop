"""Settings shared by every environment.

Configuration comes from environment variables (12-factor): the same code
artifact runs everywhere and only its environment differs. Values that vary
per environment live in .env locally and in the process environment on
servers; .env is never committed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.core.mail.utils import DNS_NAME
from django.templatetags.static import static
from django.urls import reverse_lazy
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _

from config.queue import queue_name

if TYPE_CHECKING:
    from django.http import HttpRequest

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DEMO_CATALOG = False


def _load_dotenv(path: Path) -> None:
    """Load KEY=value lines from .env without overriding the real environment.

    setdefault matters: on a server the process environment wins, so a stale
    .env can never silently override deployed configuration.
    """
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


def env(key: str, default: str = "", *, required: bool = False) -> str:
    # A line copied from .env.example and left blank is a value not given, not an empty one.
    value = os.environ.get(key) or default
    if required and not value:
        raise ImproperlyConfigured(
            f"Missing required environment variable: {key}. See .env.example."
        )
    return value


def env_bool(key: str, default: bool = False) -> bool:
    return env(key, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_optional_int(key: str) -> int | None:
    raw = env(key).strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ImproperlyConfigured(f"{key} must be a whole number. See .env.example.") from None


def env_list(key: str, default: str = "") -> list[str]:
    return [item.strip() for item in env(key, default).split(",") if item.strip()]


_HEADER_TOKEN = re.compile(r"^[A-Za-z0-9-]+$")
_SUPPLIER_SLOT_ID = re.compile(r"^[A-Z0-9][A-Z0-9_]{0,31}$")
_SUPPLIER_PROFILE_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SUPPLIER_CURRENCY = re.compile(r"^[A-Z0-9]{2,12}$")
_SUPPLIER_ALLOWED_QUERY_KEYS = frozenset(
    {
        "page",
        "limit",
        "offset",
        "cursor",
        "lang",
        "currency",
        "in_stock",
        "purchasable",
        "include_note",
    }
)
_SUPPLIER_FORBIDDEN_QUERY_SUBSTRINGS = ("key", "token", "secret", "auth", "pass")
SUPPLIER_ADAPTER_SUPPORTED_MODES: dict[str, frozenset[str]] = {
    "buyer_envelope_v2": frozenset({"full"}),
    "dual_currency_v1": frozenset({"full"}),
    "flat_catalog_v1": frozenset({"full", "in_stock_only"}),
    "paginated_catalog_v1": frozenset({"full", "in_stock_only"}),
    "parent_detail_v1": frozenset({"full", "in_stock_only"}),
}
SUPPLIER_ADAPTER_NAMES = frozenset(SUPPLIER_ADAPTER_SUPPORTED_MODES.keys())
SUPPLIER_CATALOG_MODES = frozenset({"full", "in_stock_only"})


def supplier_products_url(value: str, *, var_name: str = "SUPPLIER_PRODUCTS_URL") -> str:
    """Validate an explicit read-only HTTPS supplier endpoint from configuration."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.path
        or parsed.path == "/"
        or not parsed.path.startswith("/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ImproperlyConfigured(
            f"{var_name} must be an explicit HTTPS URL with host and path, "
            "and no query, fragment, or userinfo. See .env.example."
        )
    return cleaned


def supplier_header_name(value: str, *, var_name: str = "SUPPLIER_API_KEY_HEADER") -> str:
    """Validate an HTTP header token carrying a supplier credential."""
    cleaned = value.strip()
    if not cleaned or not _HEADER_TOKEN.fullmatch(cleaned):
        raise ImproperlyConfigured(
            f"{var_name} must be a single ASCII HTTP header token. See .env.example."
        )
    return cleaned


def supplier_worker_threads(value: str, *, default: int = 2) -> int:
    """Validate the bounded thread count for the isolated supplier Huey consumer."""
    cleaned = value.strip()
    if not cleaned:
        return default
    if not cleaned.isascii() or not cleaned.isdigit():
        raise ImproperlyConfigured(
            "SUPPLIER_WORKER_THREADS must be an integer between 1 and 12. See .env.example."
        )
    parsed = int(cleaned)
    if parsed < 1 or parsed > 12:
        raise ImproperlyConfigured(
            "SUPPLIER_WORKER_THREADS must be an integer between 1 and 12. See .env.example."
        )
    return parsed


def parse_supplier_connections(
    environ: Any = None,
) -> dict[str, dict[str, str]]:
    """Resolve explicit `.env` supplier slots keyed verbatim by `SupplierSnapshot.key`.

    Supports the legacy `SUPPLIER_PRODUCTS_URL` / `SUPPLIER_API_KEY` primary slot
    alongside any number of explicit `SUPPLIER_SLOTS` entries. Refuses duplicate
    profile keys, plain HTTP, query-string credentials, and unknown adapters.
    """
    source = os.environ if environ is None else environ
    connections: dict[str, dict[str, str]] = {}

    legacy_url = supplier_products_url(
        str(source.get("SUPPLIER_PRODUCTS_URL", "")), var_name="SUPPLIER_PRODUCTS_URL"
    )
    legacy_balance_url = supplier_products_url(
        str(source.get("SUPPLIER_BALANCE_URL", "")), var_name="SUPPLIER_BALANCE_URL"
    )
    legacy_key = str(source.get("SUPPLIER_API_KEY", "")).strip()
    legacy_header = supplier_header_name(
        str(source.get("SUPPLIER_API_KEY_HEADER", "") or "X-Api-Key"),
        var_name="SUPPLIER_API_KEY_HEADER",
    )
    if legacy_url and legacy_key:
        connections["primary"] = {
            "profile_key": "primary",
            "adapter": "buyer_envelope_v2",
            "products_url": legacy_url,
            "balance_url": legacy_balance_url,
            "api_key": legacy_key,
            "auth_header": legacy_header,
            "auth_scheme": "header",
            "catalog_mode": "full",
        }

    raw_slots = str(source.get("SUPPLIER_SLOTS", ""))
    slot_ids = [item.strip() for item in raw_slots.split(",") if item.strip()]
    seen_slots: set[str] = set()
    for slot_id in slot_ids:
        if not _SUPPLIER_SLOT_ID.fullmatch(slot_id):
            raise ImproperlyConfigured(
                f"SUPPLIER_SLOTS entry {slot_id!r} must match [A-Z0-9_]+. See .env.example."
            )
        if slot_id in seen_slots:
            raise ImproperlyConfigured(f"Duplicate slot id {slot_id!r} in SUPPLIER_SLOTS.")
        seen_slots.add(slot_id)
        prefix = f"SUPPLIER_SLOT_{slot_id}_"

        profile_key = str(source.get(f"{prefix}KEY", "")).strip()
        if not _SUPPLIER_PROFILE_KEY.fullmatch(profile_key):
            raise ImproperlyConfigured(
                f"{prefix}KEY must be a valid lowercase profile key. See .env.example."
            )
        if profile_key in connections:
            raise ImproperlyConfigured(
                f"{prefix}KEY binds duplicate supplier profile key {profile_key!r}."
            )

        adapter = str(source.get(f"{prefix}ADAPTER", "")).strip()
        if adapter not in SUPPLIER_ADAPTER_NAMES:
            raise ImproperlyConfigured(
                f"{prefix}ADAPTER must be one of {sorted(SUPPLIER_ADAPTER_NAMES)}."
            )

        products_url = supplier_products_url(
            str(source.get(f"{prefix}PRODUCTS_URL", "")),
            var_name=f"{prefix}PRODUCTS_URL",
        )
        if not products_url:
            raise ImproperlyConfigured(f"{prefix}PRODUCTS_URL is required for slot {slot_id}.")
        balance_url = supplier_products_url(
            str(source.get(f"{prefix}BALANCE_URL", "")),
            var_name=f"{prefix}BALANCE_URL",
        )

        api_key = str(source.get(f"{prefix}API_KEY", "")).strip()
        if not api_key:
            raise ImproperlyConfigured(f"{prefix}API_KEY is required for slot {slot_id}.")

        auth_scheme = str(source.get(f"{prefix}AUTH_SCHEME", "") or "header").strip().lower()
        if auth_scheme not in {"header", "bearer", "hmac_sha256"}:
            raise ImproperlyConfigured(
                f"{prefix}AUTH_SCHEME must be 'header', 'bearer', or 'hmac_sha256'; "
                "query auth is refused."
            )
        api_secret = str(source.get(f"{prefix}API_SECRET", "")).strip()
        if auth_scheme == "hmac_sha256":
            if not api_secret:
                raise ImproperlyConfigured(
                    f"{prefix}API_SECRET is required when AUTH_SCHEME is 'hmac_sha256'."
                )
        elif api_secret:
            raise ImproperlyConfigured(
                f"{prefix}API_SECRET may only be set when AUTH_SCHEME is 'hmac_sha256'."
            )
        raw_header = str(source.get(f"{prefix}AUTH_HEADER", "")).strip()
        if auth_scheme == "bearer":
            if raw_header and raw_header.lower() != "authorization":
                raise ImproperlyConfigured(
                    f"{prefix}AUTH_HEADER must be 'Authorization' or blank when using bearer auth."
                )
            auth_header = "Authorization"
        else:
            auth_header = supplier_header_name(
                raw_header or "X-Api-Key", var_name=f"{prefix}AUTH_HEADER"
            )

        raw_currency = str(source.get(f"{prefix}DEFAULT_CURRENCY", "")).strip().upper()
        if raw_currency and not _SUPPLIER_CURRENCY.fullmatch(raw_currency):
            raise ImproperlyConfigured(
                f"{prefix}DEFAULT_CURRENCY must be an uppercase currency ticker (e.g. USD, VND)."
            )

        raw_query = str(source.get(f"{prefix}QUERY", "")).strip()
        normalized_query = ""
        if raw_query:
            try:
                pairs = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True)
            except ValueError as exc:
                raise ImproperlyConfigured(
                    f"{prefix}QUERY must be a valid key=value query string."
                ) from exc
            seen_qkeys: set[str] = set()
            clean_pairs: list[tuple[str, str]] = []
            for qk, qv in pairs:
                if (
                    qk not in _SUPPLIER_ALLOWED_QUERY_KEYS
                    or qk in seen_qkeys
                    or any(bad in qk.lower() for bad in _SUPPLIER_FORBIDDEN_QUERY_SUBSTRINGS)
                ):
                    raise ImproperlyConfigured(
                        f"{prefix}QUERY contains disallowed or duplicate parameter {qk!r}."
                    )
                if (
                    not qv
                    or len(qv) > 128
                    or any(ch in qv for ch in "\x00\r\n")
                    or api_key in qv
                    or (api_secret and api_secret in qv)
                ):
                    raise ImproperlyConfigured(
                        f"{prefix}QUERY contains an invalid or secret-bearing value for {qk!r}."
                    )
                seen_qkeys.add(qk)
                clean_pairs.append((qk, qv))
            normalized_query = urlencode(clean_pairs)

        catalog_mode = str(source.get(f"{prefix}CATALOG_MODE", "") or "full").strip().lower()
        if catalog_mode not in SUPPLIER_CATALOG_MODES:
            raise ImproperlyConfigured(
                f"{prefix}CATALOG_MODE must be one of {sorted(SUPPLIER_CATALOG_MODES)}."
            )
        if catalog_mode not in SUPPLIER_ADAPTER_SUPPORTED_MODES[adapter]:
            raise ImproperlyConfigured(
                f"{prefix}CATALOG_MODE={catalog_mode!r} is not supported by adapter {adapter!r}; "
                f"supported modes: {sorted(SUPPLIER_ADAPTER_SUPPORTED_MODES[adapter])}."
            )

        connections[profile_key] = {
            "profile_key": profile_key,
            "adapter": adapter,
            "products_url": products_url,
            "balance_url": balance_url,
            "api_key": api_key,
            "api_secret": api_secret,
            "auth_header": auth_header,
            "auth_scheme": auth_scheme,
            "catalog_mode": catalog_mode,
            "default_currency": raw_currency,
            "static_query": normalized_query,
        }

    return connections


def site_url(value: str, name: str = "SITE_URL") -> str:
    """The address as scheme and host, with no trailing slash for a path to follow."""
    parsed = urlparse(value.strip())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path.strip("/")
        or parsed.query
        or parsed.fragment
    ):
        raise ImproperlyConfigured(
            f"{name} must be a scheme and a host, like https://premshop.ir; got {value!r}"
        )
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def database_from_url(url: str) -> dict[str, Any]:
    """Parse postgres://user:password@host:port/name into Django's DATABASES entry."""
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ImproperlyConfigured(f"DATABASE_URL must be a postgres:// URL, got {parsed.scheme!r}")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": parsed.path.lstrip("/"),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "",
        "PORT": str(parsed.port or ""),
        "CONN_MAX_AGE": 60,
        # A restart of PostgreSQL ends kept connections; ask before the first query of a request.
        "CONN_HEALTH_CHECKS": True,
    }


_load_dotenv(BASE_DIR / ".env")

SECRET_KEY = env("SECRET_KEY", required=True)
DEBUG = env_bool("DEBUG")
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1")
# The shop's own address. Canonical links, Open Graph tags and the links in emails
# are built on it, never on the request's Host header, which is whatever the client
# sent. Required in production (prod.py).
SITE_URL = site_url(env("SITE_URL") or "http://127.0.0.1:8000")
# The panel's own address; blank, the panel answers wherever the shop does. By host alone:
# a browser keeps one cookie jar for every port of a host.
PANEL_URL = site_url(env("PANEL_URL"), "PANEL_URL") if env("PANEL_URL") else ""
if PANEL_URL and urlsplit(PANEL_URL).hostname == urlsplit(SITE_URL).hostname:
    raise ImproperlyConfigured(
        "PANEL_URL needs a host of its own, other than SITE_URL's, like https://panel.premshop.ir."
    )
# Baked into the production image at build time; /healthz and error reports name it.
GIT_COMMIT = env("GIT_COMMIT")
# The panel's address in development and in the tests, fixed here so a .env copied from
# production cannot move it. Production reads its own from the environment (prod.py).
ADMIN_PATH = "admin/"
# The client's address from X-Real-IP, which only nginx writes; on in prod.py alone.
TRUST_PROXY_HEADERS = False

# The product form sends about twenty fields for each plan: Django's 1,000 end at some 45 plans.
DATA_UPLOAD_MAX_NUMBER_FIELDS = 5000

INSTALLED_APPS = [
    # unfold must precede django.contrib.admin: it overrides the admin templates,
    # and Django resolves templates in INSTALLED_APPS order. Unfold's own app,
    # with the panel's site in place of Unfold's (apps/core/admin_site.py).
    "apps.core.admin_site.PanelAdminConfig",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # For pg_trgm: the extension operation, the GIN index and the similarity
    # functions the catalog search falls back to.
    "django.contrib.postgres",
    "apps.accounts",
    "apps.catalog",
    "apps.cms",
    "apps.cart",
    "apps.orders",
    "apps.payments",
    "apps.notifications",
    "huey.contrib.djhuey",
    "apps.core",
]

MIDDLEWARE = [
    # Outermost, so it compresses whatever the stack below produces. The home
    # page is 27 KB of HTML and 4.9 KB compressed, which on a filtered Iranian
    # mobile link is worth more than any amount of markup trimming.
    #
    # On BREACH, because compressing a response is never free: the attack needs
    # a secret and attacker-controlled text in the SAME response, and then
    # reads the compressed size to confirm guesses. That shape does exist here
    # — /search/?q=… reflects the query into a page whose header carries the
    # logout form's CSRF token. It is defused because Django masks the token
    # with a fresh random salt per request (default since 1.10, hardened in
    # 4.1), so the bytes differ every time and no size correlates with a guess.
    # Nothing else secret reaches a response body: codes and credentials are
    # banned from every rendered surface by ADR-0008, and the session id lives
    # in a cookie, which this middleware does not touch.
    #
    # Revisit the moment a page renders a delivered credential — the order
    # detail page at S5 is the one that will want to. At that point either that
    # view opts out of compression or the credential does not go in the HTML.
    "django.middleware.gzip.GZipMiddleware",
    "apps.core.middleware.OrderPagePrivacy",
    "django.middleware.security.SecurityMiddleware",
    # Before anything that reads the path to tell the panel from the shop.
    "apps.core.middleware.HostPerSide",
    "apps.core.middleware.ContentSecurityPolicy",
    # Before everything else that might touch the cache, so its 503 wins over a
    # traceback no matter which view raised.
    "apps.core.middleware.CacheUnavailableMiddleware",
    # Before anything reads the path or the query string.
    "apps.core.middleware.RejectNul",
    # Django's, with the panel's session in a cookie of its own (ADR-0033).
    "apps.core.middleware.SessionPerSide",
    # Before the locale middleware, so the negotiation it runs never sees a
    # browser's Accept-Language unless the operator has actually chosen one,
    # and never sees the panel's choice outside the panel.
    "apps.core.middleware.PersianUnlessChosen",
    # After sessions, because that is where the chosen language is stored, and
    # before common, whose redirects depend on the active locale. Without it
    # the admin's language switch writes the choice and nothing reads it.
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    # Around Django's check: the panel's forms have a token of their own (ADR-0033).
    "apps.core.middleware.CsrfCookiePerSide",
    "django.middleware.csrf.CsrfViewMiddleware",
    # Django's, with no staff account ever signed in on the shop's side.
    "apps.core.middleware.AuthenticationPerSide",
    "apps.core.middleware.NumbersPerReader",
    "django.contrib.messages.middleware.MessageMiddleware",
    # After messages: it leaves one for the sign-in page.
    "apps.core.middleware.SignInBackToTheForm",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                # Shared site facts and catalog navigation.
                "apps.core.context.shell",
                "apps.catalog.context.navigation",
                "apps.cms.context.navigation",
                "apps.cart.context.context",
                # What the shop promises on every page; see apps/catalog/promises.py.
                "apps.catalog.promises.context",
            ],
        },
    },
]

# Django's own CSRF page renders without a request, so without the shop around it.
CSRF_FAILURE_VIEW = "apps.core.errors.csrf_failure"

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {"default": database_from_url(env("DATABASE_URL", required=True))}
DATABASES["default"]["OPTIONS"] = {
    # Without the compiling of queries: for the shop's it takes longer than it saves.
    "options": "-c pg_trgm.word_similarity_threshold=0.3 -c jit=off",
    # Seconds, for a new connection only.
    # shortcut: one already open waits as long as a frozen server does; libpq has no read limit.
    "connect_timeout": 3,
}

REDIS_URL = env("REDIS_URL", "redis://localhost:6379/0")

HUEY = {
    "name": queue_name(DATABASES["default"]),
    "huey_class": "huey.RedisHuey",
    "connection": {"url": REDIS_URL},
    "immediate": False,
    "results": False,
    # Three threads: the Telegram poll holds one for most of each minute and a long row of
    # mail another, while a sign-in code by Telegram waits for the third. flush_locks
    # clears a lock left by a worker killed mid-task, which never ran its release.
    # max_delay: an idle worker looks at the queue at least every second, so a notice
    # queued after a payment leaves within seconds rather than at the next minute's run.
    "consumer": {"workers": 3, "worker_type": "thread", "flush_locks": True, "max_delay": 1.0},
}

# Dedicated queue and consumer for supplier catalog refreshes so slow external
# fetches can never delay Telegram polling, order notifications, or unpaid sweeps.
SUPPLIER_WORKER_THREADS = supplier_worker_threads(env("SUPPLIER_WORKER_THREADS", "2"))
SUPPLIER_HUEY = {
    "name": f"{queue_name(DATABASES['default'])}_suppliers",
    "huey_class": "huey.RedisHuey",
    "connection": {"url": REDIS_URL},
    "immediate": False,
    "results": False,
    "consumer": {
        "workers": SUPPLIER_WORKER_THREADS,
        "worker_type": "thread",
        "flush_locks": True,
        "max_delay": 1.0,
    },
}

# OTP codes and rate-limit counters go through Django's cache API rather than a
# raw redis client. Two reasons: an expiring code should evaporate on its own
# instead of accumulating as dead rows someone has to sweep, and the cache API
# swaps to locmem in tests automatically, so the suite needs no running Redis.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        # Seconds, so that a frozen Redis answers as a stopped one does. Not for Huey's own
        # connections above: a worker waits on Redis for its next task.
        "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 2},
    }
}

# --- Email (ADR-0022). Transactional relay: SMTP2GO. ---
# Email is the login system: a lost OTP is a customer who cannot reach what they
# paid for. Everything here is env-driven so switching relay or port is a restart,
# not a deploy — which is also why there is no provider abstraction (ADR-0013).
EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env("EMAIL_HOST", "mail-eu.smtp2go.com")
EMAIL_PORT = int(env("EMAIL_PORT", "2525"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD")

# The port is the only encryption knob. SMTP2GO speaks implicit TLS on 465/8465/443
# and STARTTLS everywhere else; Django raises ValueError when both flags are true,
# so deriving them from the port makes that mistake unrepresentable rather than
# merely documented. Never set EMAIL_USE_TLS/EMAIL_USE_SSL in .env.
EMAIL_USE_SSL = EMAIL_PORT in {465, 8465, 443}
EMAIL_USE_TLS = not EMAIL_USE_SSL

# Django's default is None — no timeout at all. An Iran-to-Europe SMTP connection
# that blackholes would otherwise pin a web worker forever on the login path.
EMAIL_TIMEOUT = int(env("EMAIL_TIMEOUT", "10"))
SMTP2GO_API_KEY = env("SMTP2GO_API_KEY")
EMAIL_QUOTA_RESET_DATE = env("EMAIL_QUOTA_RESET_DATE")
EMAIL_QUOTA_STARTING_USAGE = env("EMAIL_QUOTA_STARTING_USAGE", "0")

# Must be a mailbox at the SMTP2GO-verified sender domain or the relay rejects the
# message and still spends quota. support@ over noreply@: it has working inbound
# forwarding, so a customer who replies is heard instead of bouncing into nothing.
# Latin brand name in the From: it is the one anchor in an inbox full of Persian
# subjects, and the owner's ruling is one spelling everywhere — "PremShop".
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "PremShop <support@premshop.ir>")
SERVER_EMAIL = env("SERVER_EMAIL", DEFAULT_FROM_EMAIL)

# The address customers are told to write to, and the Reply-To on every message.
# Separate from DEFAULT_FROM_EMAIL, which carries a display name and may change.
SUPPORT_EMAIL = env("SUPPORT_EMAIL", "support@premshop.ir")
OPERATOR_ALERT_EMAIL = env("OPERATOR_ALERT_EMAIL").strip()

# Enamad's trust seal in the shop's footer; blank, there is none.
ENAMAD_ID = env("ENAMAD_ID")
ENAMAD_CODE = env("ENAMAD_CODE")
if (ENAMAD_ID or ENAMAD_CODE) and not (
    re.fullmatch(r"[0-9]+", ENAMAD_ID) and re.fullmatch(r"[A-Za-z0-9]+", ENAMAD_CODE)
):
    raise ImproperlyConfigured(
        "ENAMAD_ID is digits and ENAMAD_CODE letters and digits, both or neither."
        " See .env.example."
    )

# The shop's Telegram bot: customers link it from the account page and receive order
# notices there. A blank token switches Telegram off entirely.
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_BOT_USERNAME = env("TELEGRAM_BOT_USERNAME").lstrip("@")
OPERATOR_TELEGRAM_CHAT_ID = env_optional_int("OPERATOR_TELEGRAM_CHAT_ID")
if TELEGRAM_BOT_TOKEN and not TELEGRAM_BOT_USERNAME:
    # Without it every link the account page opens points at nobody.
    raise ImproperlyConfigured("TELEGRAM_BOT_TOKEN needs TELEGRAM_BOT_USERNAME. See .env.example.")

# Sign-in and delivery codes by SMS (ADR-0031). "fake" keeps each message in memory for tests and
# sends nothing; a value that is neither would otherwise send nothing without a word.
SMS_BACKEND = env("SMS_BACKEND", "smsir")
if SMS_BACKEND not in ("smsir", "fake"):
    raise ImproperlyConfigured("SMS_BACKEND must be smsir or fake. See .env.example.")
SMS_IR_API_KEY = env("SMS_IR_API_KEY")
SMS_IR_TEMPLATE_ID = env("SMS_IR_TEMPLATE_ID")
SMS_IR_DELIVERY_TEMPLATE_ID = env("SMS_IR_DELIVERY_TEMPLATE_ID")
SMS_IR_LINE_NUMBER = env("SMS_IR_LINE_NUMBER")

# Read-only supplier catalog snapshot feeds. Blank disables live refreshes without
# blocking startup; real endpoints and credentials live only in .env.
SUPPLIER_PRODUCTS_URL = supplier_products_url(env("SUPPLIER_PRODUCTS_URL"))
SUPPLIER_BALANCE_URL = supplier_products_url(
    env("SUPPLIER_BALANCE_URL"), var_name="SUPPLIER_BALANCE_URL"
)
SUPPLIER_API_KEY = env("SUPPLIER_API_KEY").strip()
SUPPLIER_API_KEY_HEADER = supplier_header_name(env("SUPPLIER_API_KEY_HEADER", "X-Api-Key"))
SUPPLIER_SLOTS = env_list("SUPPLIER_SLOTS")
SUPPLIER_CONNECTIONS = parse_supplier_connections()
SUPPLIER_API_TIMEOUT = 12.0
if SMS_IR_API_KEY and not (SMS_IR_TEMPLATE_ID or SMS_IR_LINE_NUMBER):
    # With neither, every code would be refused by SMS.ir after the customer asked.
    raise ImproperlyConfigured(
        "SMS_IR_API_KEY needs SMS_IR_TEMPLATE_ID or SMS_IR_LINE_NUMBER. See .env.example."
    )
if (
    SMS_IR_API_KEY
    and SMS_IR_TEMPLATE_ID
    and not (SMS_IR_DELIVERY_TEMPLATE_ID or SMS_IR_LINE_NUMBER)
):
    # Sign-in would work while every delivery code by SMS was refused, unlogged by SMS.ir.
    raise ImproperlyConfigured(
        "Delivery codes need SMS_IR_DELIVERY_TEMPLATE_ID or SMS_IR_LINE_NUMBER. See .env.example."
    )
if not all(
    value.isdecimal()
    for value in (SMS_IR_TEMPLATE_ID, SMS_IR_DELIVERY_TEMPLATE_ID, SMS_IR_LINE_NUMBER)
    if value
):
    # SMS.ir takes these as numbers; a typo would be a crash on every code request.
    raise ImproperlyConfigured(
        "SMS_IR_TEMPLATE_ID, SMS_IR_DELIVERY_TEMPLATE_ID and SMS_IR_LINE_NUMBER are numbers."
        " See .env.example."
    )

# Django derives two things from socket.getfqdn(): the Message-ID domain and the SMTP
# EHLO name. Left alone it stamps the machine's own hostname into every customer's
# inbox, and its own source warns the lookup "can take a couple of seconds" — it runs
# before the socket exists, so EMAIL_TIMEOUT cannot bound it. Pinning the cache slot
# pre-empts the lookup entirely: no reverse DNS, no hostname leak, no stall.
DNS_NAME._fqdn = env("EMAIL_HELO_NAME", "premshop.ir")

# Set BEFORE any model in this project exists. Django allows swapping the user
# model only while the database has no tables; afterwards it is a hand-rebuilt
# schema on a live system. accounts.0001 is migration one of the whole history.
AUTH_USER_MODEL = "accounts.User"
# Django's own backend first, which the panel's password sign-in and force_login use;
# the second only names the sessions a sign-in code opened, so the panel can refuse them.
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "apps.accounts.backends.CodeSignInBackend",
    "apps.accounts.backends.PanelSignInBackend",
]

FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY")
FIELD_ENCRYPTION_KEY_FALLBACKS = env_list("FIELD_ENCRYPTION_KEY_FALLBACKS")

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/account/"
LOGOUT_REDIRECT_URL = "/"

# Django's rules, with the error sentences in this shop's words — its own Persian
# says «گذرواژه» where every screen here says «رمز عبور» (apps/accounts/validators.py).
AUTH_PASSWORD_VALIDATORS = [
    {
        # The username is the phone now, which Django's default list does not name.
        "NAME": "apps.accounts.validators.UserAttributeSimilarityValidator",
        "OPTIONS": {"user_attributes": ("phone", "email")},
    },
    {"NAME": "apps.accounts.validators.MinimumLengthValidator"},
    {"NAME": "apps.accounts.validators.CommonPasswordValidator"},
    {"NAME": "apps.accounts.validators.NumericPasswordValidator"},
]

# Persian UI; datetimes are stored in UTC and rendered in Tehran time.
# Jalali is a presentation concern only (apps.core.formatting).
LANGUAGE_CODE = "fa-ir"
# The shop is Persian; English is here so a non-Persian reader can navigate the
# panel, and it falls back to Django's own admin strings. Leaving this unset
# would offer the operator every locale Django ships.
LANGUAGES = [("fa", "فارسی"), ("en", "English")]
LOCALE_PATHS = [BASE_DIR / "locale"]
TIME_ZONE = "Asia/Tehran"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# The admin is the operator's tool until S7 builds the panel proper. Unfold makes
# Django's admin usable in RTL; the site name is the brand, in Latin, everywhere.


def _is_owner(request: HttpRequest) -> bool:
    """The supply pages show purchase prices, so only an active superuser sees them."""
    return bool(request.user.is_active and request.user.is_superuser)


def _in_section(name: str) -> Callable[[HttpRequest], bool]:
    """Lights a sidebar item on the page it links to and on every page under it."""
    return lambda request: request.path.startswith(str(reverse_lazy(name)))


UNFOLD = {
    "SITE_TITLE": "PremShop",
    "SITE_HEADER": "PremShop",
    "SITE_SUBHEADER": _("مدیریت فروشگاه"),
    "SITE_ICON": lambda request: static("icon.svg"),
    "SITE_SYMBOL": "storefront",
    "SITE_URL": "/",
    # The shop's own mark, so the panel's tab is not the browser's blank page
    # icon while the storefront's tab has a logo.
    "SITE_FAVICONS": [{"rel": "icon", "href": lambda request: static("icon.svg")}],
    # Every page, including the dashboard and the login screen. Those two
    # extend admin/base.html and unfold/layouts/unauthenticated.html directly,
    # skipping base_site.html — so a stylesheet hung on base_site's
    # `extrastyle` block reached every page but the first one the operator
    # opens, which is exactly where the font looked unloaded.
    #
    # STYLES loads *before* Unfold's own stylesheet, which does not matter
    # here: Unfold declares --font-sans inside `@layer theme`, and unlayered
    # CSS beats a layer whatever the source order.
    "STYLES": [
        lambda request: static("css/admin.css"),
        lambda request: static("css/admin-experience.css"),
    ],
    # The panel's own behaviour (static/js/admin.js), on every page for the
    # same reason: the icons and the Latin counters are on all of them.
    "SCRIPTS": [
        lambda request: static("js/admin.js"),
        lambda request: static("js/admin-experience.js"),
        lambda request: static("js/input-format.js"),
    ],
    # The first page counts the catalogue and lists what needs the operator.
    "DASHBOARD_CALLBACK": "apps.catalog.dashboard.dashboard_callback",
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": True,
    # Matches --radius-sm on the storefront, so the two do not look like two
    # products. Unfold's default is rounder than anything this project draws.
    "BORDER_RADIUS": "6px",
    # The switch the owner asked for. It needs LocaleMiddleware, wired above, and
    # a set_language URL. That one is the panel's own (config/urls.py), since the
    # switch is a form of the panel and carries its token.
    "SHOW_LANGUAGES": True,
    "LANGUAGES": {"action": reverse_lazy("admin:set_language")},
    # No LANGUAGE_FLAGS: a flag is a country, not a language, and the menu
    # already names each one in its own script. The repository also bans
    # emoji outright, and the lint caught these.
    # Ctrl+K jumps to a model. With a dozen products it is faster than the
    # sidebar, and it costs nothing to turn on.
    "COMMAND": {
        "search_models": True,
        "search_callback": "apps.orders.admin.palette_search_extras",
        "show_history": True,
    },
    "SIDEBAR": {
        "show_search": True,
        # Deliberately off: it lists every registered model including Django's
        # own plumbing, which is the bare app list this panel is replacing.
        "show_all_applications": False,
        # Translated like the models' names, so the language switch reaches
        # the sidebar; capfirst because those names are lower case in English.
        # "about" says what the page is for: under its name on the page itself, and in the guide.
        "navigation": [
            {
                "title": _("عملیات روزانه"),
                "separator": False,
                "items": [
                    {
                        # Only the logo led back to the panel's first page.
                        "title": _("خانه"),
                        "icon": "home",
                        "link": reverse_lazy("admin:index"),
                        "about": _(
                            "روزتان را از اینجا شروع کنید. روی هر سطر که بزنید، همان کار باز می‌شود."
                        ),
                    },
                    {
                        "title": _("سفارش‌ها"),
                        "icon": "receipt_long",
                        "link": reverse_lazy("admin:orders_order_changelist"),
                        "about": _(
                            "سفارش‌های پرداخت‌شده را اینجا تحویل می‌دهید و به درخواست تعویض و بازپرداخت رسیدگی می‌کنید."
                        ),
                        # Unfold lights every item whose link the address starts with, so the
                        # order pages with a sidebar item of their own would light this one too.
                        "active": lambda request: request.path.startswith(
                            str(reverse_lazy("admin:orders_order_changelist"))
                        )
                        and not request.path.startswith(
                            tuple(
                                str(reverse_lazy(f"admin:orders_order_{name}"))
                                for name in (
                                    "support_lookup",
                                    "report",
                                    "reconciliation",
                                    "unmatched",
                                    "holiday",
                                )
                            )
                        ),
                        # The list admits view or change rights, as its own page does.
                        "permission": lambda request: request.user.has_perm("orders.view_order")
                        or request.user.has_perm("orders.change_order"),
                    },
                    {
                        "title": _("پرداخت‌ها"),
                        "icon": "payments",
                        "link": reverse_lazy("admin:payments_payment_changelist"),
                        "about": _(
                            "همه‌ی پرداخت‌های ثبت‌شده، با شماره‌ی پیگیری بانک. پرداخت خارج از درگاه در صفحه‌ی همان سفارش ثبت می‌شود."
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "payments.view_payment"
                        ),
                    },
                    {
                        # A customer's support identifier in, their order out.
                        "title": _("جستجو با شناسه‌ی پشتیبانی"),
                        "icon": "person_search",
                        "link": reverse_lazy("admin:orders_order_support_lookup"),
                        "about": _(
                            "سفارش مشتری را از روی شناسه‌ای که در تلگرام فرستاده است پیدا می‌کنید."
                        ),
                        # The page admits view or change rights, as the order list does.
                        "permission": lambda request: request.user.has_perm("orders.view_order")
                        or request.user.has_perm("orders.change_order"),
                    },
                    {
                        "title": _("بررسی نظرها"),
                        "icon": "rate_review",
                        "link": reverse_lazy("admin:orders_review_changelist"),
                        "about": _("نظر خریدارها را می‌خوانید و منتشر یا پنهان می‌کنید."),
                        "permission": lambda request: request.user.has_perm("orders.view_review"),
                    },
                    # Customers are looked up while an order is handled, so they are here and not
                    # in a group of one.
                    {
                        "title": _("کاربران"),
                        "icon": "person",
                        "link": reverse_lazy("admin:accounts_user_changelist"),
                        "about": _("حساب مشتری‌ها و دسترسی همکارها به پنل."),
                        "permission": lambda request: request.user.has_perm("accounts.view_user"),
                    },
                ],
            },
            {
                "title": _("فروشگاه"),
                "separator": True,
                "items": [
                    {
                        "title": capfirst(_("محصولات")),
                        "icon": "inventory_2",
                        "link": reverse_lazy("admin:catalog_product_changelist"),
                        "about": _(
                            "محصولات را اینجا اضافه، ویرایش و منتشر می‌کنید. قیمت هر محصول در پلن‌های آن است."
                        ),
                        "active": lambda request: request.path.startswith(
                            str(reverse_lazy("admin:catalog_product_changelist"))
                        )
                        and not request.path.startswith(
                            str(reverse_lazy("admin:catalog_product_supplier"))
                        )
                        and not request.path.startswith(
                            f"{reverse_lazy('admin:catalog_product_changelist')}suppliers/"
                        ),
                        # Change rights open the list as view rights do. Not so for reviews,
                        # whose admin admits view rights only.
                        "permission": lambda request: request.user.has_perm("catalog.view_product")
                        or request.user.has_perm("catalog.change_product"),
                    },
                    {
                        # The one view of every price and margin side by side.
                        "title": capfirst(_("پلن‌ها و قیمت‌ها")),
                        "icon": "sell",
                        "link": reverse_lazy("admin:catalog_plan_changelist"),
                        "about": _("قیمت، تخفیف و موجودی هر پلن را اینجا عوض می‌کنید."),
                        "permission": lambda request: request.user.has_perm("catalog.view_plan")
                        or request.user.has_perm("catalog.change_plan"),
                    },
                    {
                        "title": capfirst(_("دسته‌بندی‌ها")),
                        "icon": "category",
                        "link": reverse_lazy("admin:catalog_category_changelist"),
                        "about": _(
                            "هر دسته‌بندی که محصول منتشرشده داشته باشد، در منوی فروشگاه دیده می‌شود."
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "catalog.view_category"
                        ),
                    },
                    {
                        "title": _("کدهای تخفیف"),
                        "icon": "percent",
                        "link": reverse_lazy("admin:orders_discountcode_changelist"),
                        "about": _("کدهایی که مشتری هنگام پرداخت وارد می‌کند تا تخفیف بگیرد."),
                        "permission": lambda request: request.user.has_perm(
                            "orders.view_discountcode"
                        ),
                    },
                ],
            },
            {
                # Owner only. Four pages of one job: compare and link offers, then watch the plans.
                "title": _("تأمین و قیمت"),
                "separator": True,
                "items": [
                    {
                        "title": _("همه‌ی پیشنهادها"),
                        "icon": "link",
                        "link": reverse_lazy("admin:catalog_product_supplier_offers"),
                        "about": _(
                            "محصولات همه‌ی تأمین‌کننده‌ها را یک‌جا فیلتر و مقایسه می‌کنید و به پلن‌ها وصل می‌کنید."
                        ),
                        "active": _in_section("admin:catalog_product_supplier_offers"),
                        "permission": _is_owner,
                    },
                    {
                        "title": _("تأمین و سود پلن‌ها"),
                        "icon": "price_check",
                        "link": reverse_lazy("admin:catalog_product_supplier_watch"),
                        "about": _(
                            "موجودی تأمین‌کننده‌ی هر پلن و سود فروش آن با قیمت امروز را "
                            "می‌بینید."
                        ),
                        "active": _in_section("admin:catalog_product_supplier_watch"),
                        "permission": _is_owner,
                    },
                    {
                        "title": _("تأمین‌کننده‌ها"),
                        "icon": "storefront",
                        "link": reverse_lazy("admin:catalog_product_supplier"),
                        "about": _("فهرست قیمت تأمین‌کننده‌ها را از اینجا به‌روز می‌کنید."),
                        "active": _in_section("admin:catalog_product_supplier"),
                        "permission": _is_owner,
                    },
                    {
                        "title": _("تغییرات پیشنهادها"),
                        "icon": "history",
                        "link": reverse_lazy("admin:catalog_product_supplier_changes"),
                        "about": _(
                            "تغییر قیمت و موجودی پیشنهادها و پیشنهادهای جدید یا حذف‌شده "
                            "را می‌بینید."
                        ),
                        "active": _in_section("admin:catalog_product_supplier_changes"),
                        "permission": _is_owner,
                    },
                ],
            },
            {
                "title": _("ویترین و تنظیمات"),
                "separator": True,
                "items": [
                    {
                        "title": _("بنرها"),
                        "icon": "image",
                        "link": reverse_lazy("admin:catalog_banner_changelist"),
                        "about": _("بنرهای صفحه‌ی اول فروشگاه را با متن، تصویر و لینک می‌سازید."),
                        "permission": lambda request: request.user.has_perm("catalog.view_banner"),
                    },
                    {
                        "title": _("صفحه‌های فروشگاه"),
                        "icon": "article",
                        "link": reverse_lazy("admin:cms_page_changelist"),
                        "about": _(
                            "متن قوانین خرید، بازگشت وجه، حریم خصوصی، درباره‌ی ما و تماس را ویرایش می‌کنید."
                        ),
                        "permission": lambda request: request.user.has_perm("cms.view_page"),
                    },
                    {
                        "title": _("تعطیلی فروشگاه"),
                        "icon": "pause_circle",
                        "link": reverse_lazy("admin:orders_order_holiday"),
                        "about": _(
                            "وقتی نمی‌توانید سفارش تحویل بدهید، فروش را اینجا می‌بندید. "
                            "برای باز کردنش، «پایان تعطیلی» را بزنید."
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "orders.change_holiday"
                        ),
                    },
                ],
            },
            {
                # Read, not worked through: what the shop sold and what it sent.
                "title": _("گزارش و پیام‌ها"),
                "separator": True,
                "items": [
                    {
                        # The bank-matching day view is reached from here, beside the money.
                        "title": _("گزارش سفارش‌ها"),
                        "icon": "monitoring",
                        "link": reverse_lazy("admin:orders_order_report"),
                        "about": _(
                            "دریافتی، بازپرداخت، سفارش‌ها و پرفروش‌های هر دوره را می‌بینید."
                        ),
                        "active": lambda request: request.path.startswith(
                            tuple(
                                str(reverse_lazy(f"admin:orders_order_{name}"))
                                for name in ("report", "reconciliation", "unmatched")
                            )
                        ),
                        # The page admits view or change rights, as the order list does.
                        "permission": lambda request: request.user.has_perm("orders.view_order")
                        or request.user.has_perm("orders.change_order"),
                    },
                    {
                        "title": _("وضعیت ارسال‌ها"),
                        "icon": "cell_tower",
                        "link": reverse_lazy("admin:notifications_messaging_status"),
                        "about": _(
                            "ببینید ایمیل، پیامک و کارهای خودکار فروشگاه درست کار می‌کند یا نه."
                        ),
                        "permission": lambda request: request.user.has_perm("core.view_mailattempt")
                        or request.user.has_perm("core.view_smsattempt")
                        or request.user.has_perm("notifications.view_notification"),
                    },
                    {
                        "title": _("پیام‌های سفارش"),
                        "icon": "mark_email_read",
                        "link": reverse_lazy("admin:notifications_notification_changelist"),
                        "about": _(
                            "پیام‌هایی که فروشگاه برای هر سفارش می‌فرستد، با وضعیت ارسال هر کدام."
                        ),
                        "active": lambda request: request.path.startswith(
                            str(reverse_lazy("admin:notifications_notification_changelist"))
                        )
                        and not request.path.startswith(
                            str(reverse_lazy("admin:notifications_messaging_status"))
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "notifications.view_notification"
                        ),
                    },
                    {
                        "title": _("تاریخچه‌ی ارسال ایمیل‌ها"),
                        "icon": "mail",
                        "link": reverse_lazy("admin:core_mailattempt_changelist"),
                        "about": _(
                            "نتیجه‌ی ارسال هر ایمیل. وقتی مشتری می‌گوید ایمیلی نگرفته است، اینجا را ببینید."
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "core.view_mailattempt"
                        ),
                    },
                    {
                        "title": _("تاریخچه‌ی ارسال پیامک‌ها"),
                        "icon": "sms",
                        "link": reverse_lazy("admin:core_smsattempt_changelist"),
                        "about": _(
                            "نتیجه‌ی ارسال هر پیامک. وقتی مشتری می‌گوید پیامک کد نرسیده است، اینجا را ببینید."
                        ),
                        "permission": lambda request: request.user.has_perm("core.view_smsattempt"),
                    },
                    {
                        "title": _("تاریخچه‌ی ورود به پنل"),
                        "icon": "lock",
                        "link": reverse_lazy("admin:accounts_panelsigninevent_changelist"),
                        "about": _("تلاش‌های ورود به پنل با حساب‌های همکار و نتیجه‌ی هر کدام."),
                        "permission": lambda request: request.user.has_perm(
                            "accounts.view_panelsigninevent"
                        ),
                    },
                    {
                        "title": _("تاریخچه‌ی دیدن اطلاعات محرمانه"),
                        "icon": "visibility",
                        "link": reverse_lazy("admin:orders_credentialaccesslog_changelist"),
                        "about": _(
                            "هر بار که همکاری اطلاعات فعال‌سازی یا تحویل یک مشتری را باز کرده است، با زمان، سفارش و نشانی شبکه."
                        ),
                        "permission": lambda request: request.user.has_perm(
                            "orders.view_credentialaccesslog"
                        ),
                    },
                ],
            },
        ],
    },
    # Cobalt is shared with the storefront. Unfold's own default ramp is violet, and
    # "R G B" triples are converted to rgb() for it (unfold/utils.convert_color).
    "COLORS": {
        # The dark end of the greys, taken from the panel's own tokens (--panel-surface, a line
        # between two rows, --panel-line): Unfold's bluer ones stood beside them on every page.
        "base": {"700": "57 67 84", "800": "44 53 69", "900": "24 29 38"},
        "primary": {
            "50": "237 242 255",
            "100": "220 230 253",
            "200": "187 206 249",
            "300": "145 175 241",
            "400": "94 137 230",
            "500": "55 105 221",
            "600": "36 89 211",
            "700": "25 70 176",
            "800": "23 59 142",
            "900": "24 51 111",
            "950": "18 32 65",
        },
    },
}

# Never log request bodies: they carry credentials and customer input (ADR-0007).
LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"private_links": {"()": "apps.core.observability.PrivateLinkFilter"}},
    "formatters": {
        "standard": {
            "format": "{asctime} {levelname} {name} {message}",
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
            "filters": ["private_links"],
        },
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.server": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        # Without a handler here each worker adds its own beside the shop's.
        "huey": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
